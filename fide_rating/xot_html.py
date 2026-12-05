"""XOT world rating page: the main site's generator (shift1800_html.py) in XOT
mode, so both lists look and work the same. Reads xot_snapshots.json (written
by xot_rating.py), writes pages_xot/index.html."""
import os
import runpy
import sys

sys.argv = [sys.argv[0], '--xot']
runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'shift1800_html.py'), run_name='__main__')
