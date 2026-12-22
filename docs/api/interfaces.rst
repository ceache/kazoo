.. _interfaces_module:

:mod:`kazoo.interfaces`
----------------------------

.. automodule:: kazoo.interfaces

Public API
++++++++++

The asynchronous methods of :class:`~kazoo.client.KazooClient` return an
object implementing :class:`IAsyncResult`. To have a callback called on
completion, register it with :meth:`IAsyncResult.rawlink`. Don't create these
objects yourself.

  .. autoclass:: IAsyncResult
     :members:
