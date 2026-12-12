# Streaming upload cleanup is delayed

When an ASGI upload passes through HTTP middleware, the downstream app can
receive the expected body chunks and send its response, yet cleanup of the
request body reader is left to garbage collection. This can happen even on a
successful upload, and also when the app replies after the first chunk or
fails before reading the rest. A form upload rejected partway through can show
the same delayed cleanup.

Request body readers managed by the framework should be released promptly when
the framework is done reading, including on early exit or error. Applications
should still receive the same body bytes, end-of-body and disconnect messages,
and errors. An early response must not wait for the rest of the upload.
