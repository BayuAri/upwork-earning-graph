# PyInstaller recipe. Run through desktop/build.sh.
import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = os.path.dirname(SPECPATH)

django_data = [
    (src, dest)
    for src, dest in collect_data_files("django")
    # English only: the other translations are most of Django's size.
    if "/locale/" not in src or "/locale/en/" in src
]

# Listed one by one so that .env and local databases can never be bundled.
datas = django_data + [
    (os.path.join(ROOT, "templates"), "templates"),
    (os.path.join(ROOT, "static"), "static"),
    (os.path.join(ROOT, "upworkapi", "templates"), "upworkapi/templates"),
    (os.path.join(ROOT, "desktop", "templates"), "desktop/templates"),
]

hiddenimports = ["keyring.backends.macOS"]
for package in ("django", "upworkapi", "upwork_earning_graph", "desktop"):
    hiddenimports += collect_submodules(
        package,
        filter=lambda name: ".tests" not in name
        and not name.startswith(("django.contrib.gis", "django.contrib.postgres")),
    )

a = Analysis(
    [os.path.join(ROOT, "desktop", "launcher.py")],
    pathex=[ROOT],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "psycopg2", "MySQLdb", "boto3", "storages", "PIL"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, exclude_binaries=True, name="Earning Graph", console=False,
    codesign_identity=os.environ.get("SIGN_IDENTITY") or None,
)
coll = COLLECT(exe, a.binaries, a.datas, name="Earning Graph")
app = BUNDLE(
    coll,
    name="Earning Graph.app",
    icon=os.path.join(ROOT, "build", "icon.icns"),
    bundle_identifier="com.aijogja.earning-graph",
    version=os.environ.get("APP_VERSION", "1.0.0"),
    info_plist={
        "NSHighResolutionCapable": True,
        "LSApplicationCategoryType": "public.app-category.business",
        # The window loads pages from the app's own server on this Mac.
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
    },
)
