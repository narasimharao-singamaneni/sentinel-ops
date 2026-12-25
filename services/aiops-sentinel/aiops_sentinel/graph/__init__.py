"""Graph package (design D2/D3) — state schemas, nodes, workflow.

Task 5.1 lands ``state.py`` (the design's Data Structures, verbatim);
5.3 lands ``nodes.py`` + ``workflow.py``. This __init__ stays import-cheap
on purpose: ``tools/models.py`` re-exports two schemas from here, and the
package must not pull in the graph machinery (nodes -> tools -> models
would otherwise close a loop).
"""