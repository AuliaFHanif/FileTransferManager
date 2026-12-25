from .mtp.wpd_upload import _worker


def main() -> None:
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "--wpd-worker":
        import json
        raise SystemExit(_worker(json.loads(sys.argv[2])))
    from .ui.app import run_app
    raise SystemExit(run_app())
