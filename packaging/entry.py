"""PyInstaller entry point for nse-mcp.exe."""
import sys

from nse_mcp.server import main

if __name__ == "__main__":
    sys.exit(main())
