# Compressed HTTP responses lose bytes during incremental reads

Reading some compressed responses with `HTTPResponse.read(amt)` or
`HTTPResponse.stream(amt)` silently loses bytes at the end of the body.
This can also happen with more than one encoding listed in `Content-Encoding`.
Reading or streaming a valid response to completion should return the exact
original body regardless of how it is split across reads. When decoding is
turned off, callers should get the original encoded bytes instead.

After a full `read(cache_content=True)`, a subsequent read at EOF should
return `b""` without discarding the body available through `response.data`.
A zero-byte read should not consume the body, and an empty response should
end normally.

Submit a unified Git diff as `candidate.patch`. To run standalone pytest
reproductions from the repository root, use:

```sh
PYTHONPATH=src pytest -q --noconftest --disable-plugin-autoload path/to/reproduction_test.py
```

A source snapshot without Git metadata may need an editable install with an
explicit build version before it can be imported:
`SETUPTOOLS_SCM_PRETEND_VERSION_FOR_URLLIB3=0.0.0 python -m pip install -e .`.
