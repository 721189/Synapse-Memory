import os
import sys
sys.path.insert(0, os.path.abspath('../sdk/python'))

project = 'Synapse Memory'
copyright = '2026, Synapse Memory contributors'
author = 'Synapse Memory contributors'
extensions = [
    'sphinx.ext.autodoc',
    'sphinx.ext.napoleon',
    'sphinx.ext.viewcode',
]
exclude_patterns = ['_build', 'Thumbs.db', '.DS_Store']
templates_path = []
html_static_path = []
html_theme = 'sphinx_rtd_theme'
