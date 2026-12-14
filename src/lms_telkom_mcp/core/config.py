from pathlib import Path

LMS_DOMAIN = "lms.telkomuniversity.ac.id"
# Moodle redirects some files to this signed object storage. It needs no session.
STORAGE_HOST = "lmstest.telkomuniversity.ac.id"
LMS_CHECK_URL = f"https://{LMS_DOMAIN}/my/"
LMS_OIDC_URL = f"https://{LMS_DOMAIN}/auth/oidc/?source=loginpage"
CACHE_DIR = Path.home() / ".cache" / "lms-telkom-mcp"

USER_AGENT = (
    "Mozilla/5.0 (X-UA-Compatible; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
