"""
Danger Room conftest.py
=======================
Shared pytest fixtures for TooLoo Swarm-generated test suites.
"""
import sys
from pathlib import Path

# Make the payload directory importable
sys.path.insert(0, str(Path(__file__).parent / "payload"))
