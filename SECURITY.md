# Security policy

## Supported versions

The `main` branch and the latest `0.1.x` release receive security fixes. This is
a pre-1.0 reference runtime; there is no LTS commitment.

## Reporting a vulnerability

After the repository is published, use GitHub's **Security → Report a
vulnerability** private advisory flow. Do not open a public issue for an
unfixed bypass and do not attach real company logs, API keys, customer data or
internal prompts.

Useful reports include the affected commit, the smallest synthetic reproduction,
the security property that was violated and which test or assertion should have
caught it. Candidate in-scope classes:

- a model call that causes a write without a matching allow decision;
- an approval that remains usable after input, argument or tool-contract change;
- a duplicate effective write after a crash that the idempotency contract should
  have prevented;
- bypass of the evidence/revision gate or artifact hash check;
- MCP bearer-token bypass or an unexpected route from a tool container to the
  ledger, API or public internet in the supplied Compose topology;
- API authorization bypass when a token is configured.

The documented decision to verify provenance rather than semantic truth, the
trust placed in tool server images, and the single-operator limitations are not
by themselves vulnerabilities, but we welcome concrete counterexamples showing
that the documented guarantees are stronger than the implementation.

## Handling secrets

Never put real credentials, customer data or internal system details in an
issue, trace bundle, test fixture or pull request. The shipped data is
synthetic. Run input, tool results, artifacts and exported traces are stored
without general redaction; treat a trace as potentially sensitive.
