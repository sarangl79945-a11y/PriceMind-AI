from pathlib import Path
from dotenv import load_dotenv
import os

env_path = Path(r"C:\PriceMind_AI\.env")

print("Checking .env file...")
print("File exists:", env_path.is_file())

load_dotenv(dotenv_path=env_path)

for name in [
    "AMAZON_ACCESS_KEY_ID",
    "AMAZON_SECRET_ACCESS_KEY",
    "AMAZON_ASSOCIATE_TAG",
]:
    print(f"{name}: {'PRESENT' if os.getenv(name) else 'MISSING'}")
