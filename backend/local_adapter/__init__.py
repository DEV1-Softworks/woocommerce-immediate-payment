"""Local stand-in for API Gateway: serves the routes in ``deployment.json`` over plain HTTP.

Each request is turned into an API Gateway HTTP API (payload format 2.0) event and passed to
the same Lambda handler that runs in AWS. Development and end-to-end tests only: this
package is never bundled into a Lambda function.
"""
