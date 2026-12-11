.. _thread_handler_module:

:mod:`kazoo.handlers.threading`
-------------------------------

.. automodule:: kazoo.handlers.threading

Public API
++++++++++

Create an instance and pass it to :class:`~kazoo.client.KazooClient` as
``handler=``. The handler's methods and attributes are internal.

    .. autoclass:: SequentialThreadingHandler
