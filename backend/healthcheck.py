import os
import sys
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8000/api/v1/health"


def check_health(url: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= response.status < 300
    except (OSError, ValueError):
        return False


def main() -> int:
    url = os.environ.get("MLM_HEALTHCHECK_URL", DEFAULT_URL)
    return 0 if check_health(url) else 1


if __name__ == "__main__":
    sys.exit(main())
