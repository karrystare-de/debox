"""Feature modules, one package per kind of source or tool area.

``database`` holds the database adapter interface, engine-neutral handlers and
engine implementations under ``database/types/<platform>``. Other kinds of
sources (files, HTTP APIs, object storage) get sibling packages.
"""
