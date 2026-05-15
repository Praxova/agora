"""Entry point for running the hybrid bridge as a module.

Usage: python -m agora.hybrid.bridge
"""

from agora.hybrid.bridge import mcp

if __name__ == "__main__":
    mcp.run()
