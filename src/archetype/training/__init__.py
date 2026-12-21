"""
training-data production helpers.

coin records, post-trade watches, and the archive of old runs.
the produced files stay under gitignored data/.
"""

from archetype.training.archive import archive_old_runs

__all__ = ["archive_old_runs"]
