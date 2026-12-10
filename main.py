"""
EHR-MCP: Framework-Agnostic Interoperability Protocol
Entry point for the MCP server.

Vendor-agnostic — works with any FHIR R4 compliant EHR:
  Epic, Cerner, Oracle Health, Meditech, etc.

Auth: SMART-on-FHIR Backend Services (system-to-system)
"""

from dotenv import load_dotenv

load_dotenv()  # Must run before ehr_mcp imports to populate env vars  # noqa: E402

from ehr_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    main()
