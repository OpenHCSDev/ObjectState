ObjectState Documentation
=========================

``objectstate`` manages editable, resolvable Python configuration objects across nested scopes. It separates authored field overrides (where ``None`` means inherit from an enclosing scope or ancestor class) from resolved runtime values, tracks provenance for every field, and records a branching snapshot history across registered scopes.

.. toctree::
   :maxdepth: 2
   :caption: Tutorials

   tutorials/getting_started

.. toctree::
   :maxdepth: 2
   :caption: How-To Guides

   how_to/manage_scopes_and_history

.. toctree::
   :maxdepth: 2
   :caption: Reference

   reference/api

.. toctree::
   :maxdepth: 2
   :caption: Explanation

   explanation/dual_axis_inheritance
