import sys


if __name__ == "__main__":
    if sys.argv[1:] == ["--mcp-stdio"]:
        from pc_client.mcp_local import stdio_main
        raise SystemExit(stdio_main())

    from pc_client.app import main
    raise SystemExit(main())
