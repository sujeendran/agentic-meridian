"""Public data (docs/S7_SPEC.md, "Public data"): allowlisted sources and the weekly conversion.

sources.py  the source registry: request URLs built from structured parameters only, the
            fetch through an injectable HTTP getter, response parsing
weekly.py   a fetched series on the project's week grid
job.py      the fetch_public_series io-lane job and its finalize (project files + approval)
"""
