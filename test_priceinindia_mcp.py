
import asyncio
import json
from mcp import Client

MCP_URL = "https://mcp.priceinindia.website/mcp"


def get_tool_details(tool):
    """Convert an MCP tool object into a printable dictionary."""

    if hasattr(tool, "model_dump"):
        return tool.model_dump(
            by_alias=True,
            exclude_none=True
        )

    if isinstance(tool, dict):
        return tool

    return {
        "name": getattr(tool, "name", "Unknown"),
        "description": getattr(tool, "description", ""),
        "inputSchema": getattr(tool, "inputSchema", None),
    }


async def main():
    print("=" * 60)
    print("PriceMind AI - PriceInIndia MCP Test")
    print("=" * 60)

    try:
        print("\nConnecting to PriceInIndia MCP...")

        async with Client(MCP_URL) as client:
            print("Connection successful!")

            result = await client.list_tools()

            print(f"\nTools discovered: {len(result.tools)}")

            for tool in result.tools:
                print("\n" + "-" * 60)

                try:
                    details = get_tool_details(tool)

                    print(json.dumps(
                        details,
                        indent=2,
                        ensure_ascii=False,
                        default=str
                    ))

                except Exception as tool_error:
                    print(f"Could not inspect this tool: {tool_error}")

            print("\n" + "=" * 60)
            print("TOOL DISCOVERY COMPLETED")
            print("=" * 60)

    except Exception as error:
        print("\nMCP connection or discovery failed.")
        print(f"Error type: {type(error).__name__}")
        print(f"Error details: {error}")


if __name__ == "__main__":
    asyncio.run(main())
