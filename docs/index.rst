bots: Making LLM Tool Use Convenient and Powerful
=================================================

Overview
--------

**bots** (*bɒts*), *n.pl.* : Language Models which are instruct-tuned, have the ability to use tools, and are encapsulated with model parameters, metadata, and conversation history.

The bots library provides a structured interface for working with such agents, aiming to make LLM tools more convenient, accessible, and sharable for developers and researchers.

Foundation (bots.foundation)
----------------------------

- Tool handling: any well-structured Python function can be used by a bot
- A simple primary interface: ``bot.respond()``, with supporting operations ``add_tools()``, ``save()``, ``load()``, and ``chat()``
- Tree-based conversation management:

  - Conversation histories are a linked tree
  - Conversations can branch, so you can explore several paths
  - Only the path from the root to the current node is sent to the model
  - A saved bot records the node it was on, and a loaded bot resumes there

- Abstract base classes that wrap an LLM API in the common "bot" interface
- Implementations for Anthropic (``AnthropicBot``), OpenAI (``ChatGPT_Bot``), and Google (``GeminiBot``)
- Portability: a ``.bot`` file holds the conversation, the tools as source code, and the configuration
- One model registry (``bots.foundation.models``) with prices, limits, and retirement status

Contents
--------

.. toctree::
   :maxdepth: 2
   :caption: Documentation:

   source/modules

Key Features
------------

CLI (bots.dev.cli)
~~~~~~~~~~~~~~~~~~

.. code-block:: bash

   python -m bots.dev.cli
   python -m bots.dev.cli mybot.bot

- Interactive terminal for working with a bot
- Conversation tree navigation (``/up``, ``/down``, ``/left``, ``/right``, ``/label``, ``/leaf``)
- Autonomous mode (``/auto``): the bot works until it stops using tools
- Functional prompts from the terminal (``/fp``, ``/broadcast_fp``, ``/combine_leaves``)
- Tool visibility controls (``/verbose``, ``/quiet``)
- Save and load bot states (``/save``, ``/load``), with automatic backups (``/undo``)
- Python and PowerShell execution tools by default

Tool System (bots.tools)
~~~~~~~~~~~~~~~~~~~~~~~~

- Tool requirements:

  - A clear docstring that says when and how to use the tool
  - Errors returned as text rather than raised
  - Predictable return formats
  - Self-contained, with explicit dependencies

- Built-in tools for:

  - Viewing and editing files (``code_tools``, ``python_edit``, ``markdown_edit``)
  - Running Python and PowerShell (``python_execution_tool``, ``terminal_tools``)
  - Web search (``web_tool``)
  - Branching and context management for the bot itself (``self_tools``)

- Tools are saved with the bot and restored on load

Functional Prompts (bots.flows.functional_prompts)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- Core operations: ``chain()``, ``branch()``, ``tree_of_thought()``
- Iteration control: ``prompt_while()``, ``chain_while()``, ``branch_while()``
- Parallel execution: ``par_branch()``, ``par_branch_while()``, ``par_dispatch()``
- Work on a whole tree: ``broadcast_to_leaves()``, ``broadcast_fp()``, ``recombine()``

API Reference
-------------

.. toctree::
   :maxdepth: 3
   :caption: API Documentation:

   source/bots

Indices and Tables
------------------

* :ref:`genindex`
* :ref:`modindex`
* :ref:`search`
