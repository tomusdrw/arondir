# Remember admin sign-in

1. Keep the 12-hour default. Offer 30 days on the [dashboard sign-in form](../arondir/web.py) and preserve the choice after a failed attempt.
2. Use the same lifetime for the signed expiry and the cookie's `Max-Age`. Keep the existing session format and logout flow.
3. [Test both expiry boundaries](../tests/test_web.py) with the server clock advanced independently of the browser. Check the form at desktop and mobile widths and verify that the session survives a browser restart.
