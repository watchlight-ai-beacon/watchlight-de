"""One adapter per plugin.

Each adapter imports its framework only when it is built, so importing
this package needs no framework. Install an adapter's extra to use it:

* ``langchain``: :class:`~.langchain.LangChainAdapter`, extra
  ``watchlight-agent-sdk-testing[compat-langchain]``.
"""
