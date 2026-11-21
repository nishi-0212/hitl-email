"""Load settings from a .env file in the project root before any module reads them.
Variables already set in the shell take precedence over .env."""
import os

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
