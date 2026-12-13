"""Shared application core: the CLI and web adapters call only this package for behaviour.

Adapters parse input and render. Validation, resource conflicts, TX safety, status and job control live here, so
both interfaces behave the same.
"""
