# upwork-earning-graph
About Upwork Earning Graph (https://upwork.aijogja.com)

## Requirements
- Python 3.12
- Django 4.2

## Development
- create virtualenv
- pip install -r requirements.txt
- create `.env` file
-  run server (LAN): `python3 manage.py runserver 192.168.0.138:8000`

## `.env` file
Here are the `.env` file
```
DEBUG=on
SECRET_KEY=secret
ALLOWED_HOSTS=
DATABASE_URL=psql://docker:docker@127.0.0.1:5432/upwork_earning_graph
UPWORK_PUBLIC_KEY=upwork-public-key
UPWORK_SECRET_KEY=upwork-secret-key
UPWORK_CALLBACK_URL=http://localhost:8000/callback/
```

Notes:
- `UPWORK_CALLBACK_URL` must exactly match the Redirect URI configured in your Upwork app (scheme/host/port/path, including the trailing slash).
- Start the OAuth flow from `http://<host>:8000/auth/` (so the `state` value is stored in the session).

## macOS app
Run Earning Graph in its own window, without a terminal or a database server. The code is in `desktop/`.

The steps are the same on Apple Silicon (M1 and later) and Intel. The build has been tested on Apple Silicon; Intel has not been tested yet.

### Build and install
1. Install Python 3.12 with the [macOS installer](https://www.python.org/ftp/python/3.12.10/python-3.12.10-macos11.pkg) (it works on both types of Mac).
2. Install Apple's command line tools. If they are already installed, carry on.

   ```bash
   xcode-select --install
   ```

3. Download the code:

   ```bash
   git clone -b feature/scope-probe https://github.com/BayuAri/upwork-earning-graph.git ~/upwork-earning-graph
   ```

4. Build the DMG. It worked if the last line starts with `Built dist/Earning-Graph-`. Warnings about `Hidden import ... not found` are harmless.

   ```bash
   cd ~/upwork-earning-graph && desktop/build.sh
   ```

5. Open the DMG, then drag **Earning Graph** into **Applications**:

   ```bash
   open ~/upwork-earning-graph/dist/*.dmg
   ```

The DMG works on the type of Mac it was built on: `arm64` is for Apple Silicon, `x86_64` is for Intel. It is not signed with an Apple Developer ID, so macOS blocks it by default when it is downloaded to another Mac.

### Sign in
**Authentication** signs you in through https://upwork.aijogja.com, without an API key. This needs a website version that includes the app sign-in (`/app/`). If the app says that sign-in is not available, use your own Upwork API key:

1. Request a key on [Upwork's API keys page](https://www.upwork.com/developer/keys). Upwork may need to approve it first.
2. Set its callback URL to exactly `http://127.0.0.1:8000/callback/`.
3. In the app's menu bar, choose **Go → Use Your Own API Key…** and enter the key and secret. They are saved in the macOS Keychain.
4. Click **Authentication** and approve in the browser. Port 8000 must be free while you sign in, so stop the development server first.

### Update
```bash
cd ~/upwork-earning-graph && git pull && desktop/build.sh
```

Install the new DMG over the old app. macOS may ask to allow Keychain access again.

## Contribution
To contribute, please setup in you local environment.

### Rules:
- Please follow our guideline [Karamel Style](https://github.com/KaramelDev/Karamel-Style-Guide-Standart/blob/master/BACKEND.md)
- Before run `git add`, please run following command `black .` to reformat the code standard pep8.
- We use pre-commit hooks to ensure code quality. Before committing your changes, please set up pre-commit:

  ```bash
  # Install pre-commit
  pip install pre-commit

  # Activate pre-commit hooks in the repository
  pre-commit install
  ```

- Pre-commit will automatically run Black and other checks before each commit. If any check fails, the commit will be aborted until you fix the issues.
- You can run pre-commit manually on all files:

  ```bash
  pre-commit run --all-files
  ```
