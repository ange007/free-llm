# compat: the old module name; an outside updater checks that this file exists. Removed before the public release.
import sys, hookstate
sys.modules[__name__] = hookstate
