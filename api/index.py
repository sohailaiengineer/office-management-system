"""
Office Management System (OMS) - Vercel Serverless Entry Point
Exposes the Flask WSGI `app` instance without shadowing the `app/` package.
"""
import os
import sys

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from run import app
