"""AIM for Scale country research agent.

Researches one country's livestock sector against an AIM for Scale Innovation Package and
produces Excel research sheets where every finding links to a quoted source.

How the package fits together (in pipeline order):

    cli.py        Command-line entry point. One command per pipeline step.
    research.py   Step 1 (search + triage), step 3 (extract), step 5a (summary).
    documents.py  Step 2 (read): downloads, page text, quote lookup, file retention.
    verify.py     Step 4 (verify): duplicate merging, quote checks, agreement, conflicts.
    sheets.py     Step 5b (produce): the Excel workbook.

Supporting modules:

    llm.py        The pipeline's single doorway to a model; picks the provider by model name.
    providers/    One module per provider (claude.py, gemini.py) with the same functions.
    prompts.py    The text sent to the model at each step.
    schemas.py    Research sheet fields and the shapes the model must return.
    db.py         Database tables (the source of truth; Excel is generated from it).
    taxonomy.py   Loads an Innovation Package's components and activities.
    evals.py      Scores results against a human answer key.
    config.py     Paths, model name, starting sources and limits.
"""
