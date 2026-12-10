"""Optional reviewer implementations. Each imports its client library lazily.

``foundry_exec.reviewers.openai_compat``: any OpenAI-compatible chat-completions model
(``pip install 'foundry-exec[openai]'``, or pass your own client object).

A reviewer is just a callable, so you do not need this package: any function taking a
``JudgeContext`` / ``AuditContext`` and returning a ``JudgeDecision`` / ``AuditDecision``
works.
"""
