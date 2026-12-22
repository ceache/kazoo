.. _security_module:

:mod:`kazoo.security`
----------------------------

.. automodule:: kazoo.security

Public API
++++++++++

    .. autoclass:: ACL

    .. autoclass:: Id

    .. autoclass:: Permissions

    .. autofunction:: make_digest_acl

    .. autodata:: OPEN_ACL_UNSAFE

    .. autodata:: CREATOR_ALL_ACL

    .. autodata:: READ_ACL_UNSAFE

    .. autodata:: ANYONE_ID_UNSAFE

    .. autodata:: AUTH_IDS

Private API
+++++++++++

    .. autofunction:: make_acl

    .. autofunction:: make_digest_acl_credential
