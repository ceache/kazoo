.. _eventlet_handler_module:

:mod:`kazoo.handlers.eventlet`
----------------------------

.. automodule:: kazoo.handlers.eventlet

Public API
++++++++++

Create an instance and pass it to :class:`~kazoo.client.KazooClient` as
``handler=``. The handler's methods and attributes are internal.

    .. autoclass:: SequentialEventletHandler
