"""A fake age binary at the subprocess boundary of encryption tests."""

RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"
# Another syntactically valid recipient: "age1" and 58 characters of the bech32 alphabet.
OTHER_RECIPIENT = "age1" + ("qpzry9x8gf2tvdw0s3jn54khce6mua7l" * 2)[:58]
