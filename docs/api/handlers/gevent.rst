.. _gevent_handler_module:

:mod:`kazoo.handlers.gevent`
----------------------------

.. automodule:: kazoo.handlers.gevent

Public API
++++++++++

Create an instance and pass it to :class:`~kazoo.client.KazooClient` as
``handler=``. The handler's methods and attributes are internal.

    .. autoclass:: SequentialGeventHandler
