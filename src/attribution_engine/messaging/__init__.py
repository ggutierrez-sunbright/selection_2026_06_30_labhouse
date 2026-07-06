"""messaging: the broker machinery and the queue schemas shared across services.

client holds the reusable connect/declare/publish/disconnect machinery.
Per-domain subpackages (ingest, adnetwork, ...) own their queues and wire schemas.
"""
