"""multi-agent-bot mcp [--wait-max SECONDS] | run-job <project> <job_id> | browser-mcp --root <project> | --version"""
import sys


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else "mcp"
    if command in ('--build-info', '--verify-source'):
        import json
        from . import build_info
        result = build_info.current() if command == '--build-info' else build_info.verify(argv[1])
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get('matches', True) else 1
    if command in ("--version", "version"):
        from . import VERSION
        print(VERSION)
        return 0
    if command == "mcp":
        from . import server
        if "--wait-max" in argv:
            server.WAIT_MAX = max(10, int(argv[argv.index("--wait-max") + 1]))
        server.serve()
        return 0
    if command == "run-job" and len(argv) == 3:
        from .runner import run_job
        run_job(argv[1], argv[2])
        return 0
    if command == "browser-mcp":
        # The reviewer's real browser; --root is the project whose files it may open.
        import os
        from . import browser
        browser.serve(argv[argv.index("--root") + 1] if "--root" in argv else os.getcwd(),
                      job_id=argv[argv.index('--job-id') + 1] if '--job-id' in argv else None,
                      evidence_root=argv[argv.index('--evidence-root') + 1] if '--evidence-root' in argv else None)
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
