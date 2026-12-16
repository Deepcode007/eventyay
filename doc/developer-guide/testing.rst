.. _checksandtests:

Testing and CI
==============

Run the following commands from ``app/`` after completing the
:doc:`local development setup <local-development>`. Start PostgreSQL and
Redis before running the suite. For database-backed tests, your PostgreSQL
role must be able to create a test database.

Stable test suite
-----------------

CI runs the tests in ``tests/stable/`` with the unified Django settings.

.. code-block:: bash

   DJANGO_SETTINGS_MODULE=eventyay.config.settings pytest tests/stable

For a smaller run, pass the path to a test file under ``tests/stable/``.
Add new tests that should run in CI to this directory.

Talk and ticket test collection
-------------------------------

CI checks that pytest can discover the tests in ``tests/talk/`` and
``tests/tickets/``. These collection checks end before test execution.

.. code-block:: bash

   pytest --collect-only tests/talk/ -q
   pytest --collect-only tests/tickets/ -q
