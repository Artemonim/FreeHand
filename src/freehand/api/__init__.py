"""Transport and presentation boundaries of the local web service.

Modules here depend on domain modules in one direction only: `freehand.api` never imports `freehand.server`,
`freehand.control` or `freehand.workbench`. The server handler and the controller stay the explicit state owners.
"""
