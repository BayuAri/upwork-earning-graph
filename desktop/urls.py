from django.http import HttpResponseNotFound
from django.urls import include, path, re_path

from desktop import views

urlpatterns = [
    path("desktop/setup/", views.setup, name="desktop_setup"),
    path("desktop/signin/", views.signin_wait, name="desktop_signin"),
    path("desktop/signin/status/", views.signin_status, name="desktop_signin_status"),
    path("desktop/signin/finish/", views.signin_finish, name="desktop_signin_finish"),
    # The website's half of the app sign-in has no use inside the app.
    re_path(r"^app/", lambda request: HttpResponseNotFound()),
    path("auth/", views.auth),  # before the website's own /auth/
    path("", include("upwork_earning_graph.urls")),
]
