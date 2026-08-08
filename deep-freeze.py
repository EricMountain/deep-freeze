#!/usr/bin/env python3

import sys

from backup import Coordinator
from backup.lock import AlreadyRunning

c = Coordinator()
try:
    c.run()
except AlreadyRunning as e:
    print(e, file=sys.stderr)
    sys.exit(75)  # transient error, matches the deep-freeze wrapper's other skip conditions
