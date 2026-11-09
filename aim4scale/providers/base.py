"""Things every provider shares."""


class LLMError(Exception):
    """The model declined, the API failed, or the reply was unusable.

    Every provider raises only this, so the pipeline can record the failure on a document
    and carry on without knowing which provider was used.
    """


# The shared effort setting (config.EFFORT) uses these names. Each provider maps them onto
# its own controls.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
