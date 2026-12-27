import asyncio
import json
from mcp import Client

MCP_URL = "https://mcp.priceinindia.website/mcp"


async def main():
    print("PriceMind AI - Live Product Search Test")

    try:
        async with Client(MCP_URL) as client:
            print("Connected to PriceInIndia!")

            result = await client.call_tool(
                "search_products",
                {"query": "iPhone 15"}
            )

            print("\nSearch result:")
            if hasattr(result, "model_dump"):
                print(json.dumps(
                    result.model_dump(
                        by_alias=True,
                        exclude_none=True
                    ),
                    indent=2,
                    ensure_ascii=False,
                    default=str
                ))
            else:
                print(result)

    except Exception as error:
        print("\nSearch test failed.")
        print(type(error).__name__)
        print(error)


if __name__ == "__main__":
    asyncio.run(main())