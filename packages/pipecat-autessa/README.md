# pipecat-autessa

Part of [pipecat-autessa](https://github.com/Autessa-Inc/pipecat-autessa), the official Autessa integration for Pipecat. Needs an Autessa API key: [get a free developer key](https://builder.autessa.com/get-api-key).

All five Autessa packages for [Pipecat](https://github.com/pipecat-ai/pipecat) in one install. It has no code of its own.

```bash
pip install pipecat-autessa
```

It installs:

- [`pipecat-autessa-firewall`](https://github.com/Autessa-Inc/pipecat-autessa/tree/main/packages/pipecat-autessa-firewall#readme): checks what callers say and what your bot says
- [`pipecat-autessa-redact`](https://github.com/Autessa-Inc/pipecat-autessa/tree/main/packages/pipecat-autessa-redact#readme): records the call and redacts card numbers and other sensitive data
- [`pipecat-autessa-evals`](https://github.com/Autessa-Inc/pipecat-autessa/tree/main/packages/pipecat-autessa-evals#readme): grades the call when it ends
- [`pipecat-autessa-cards`](https://github.com/Autessa-Inc/pipecat-autessa/tree/main/packages/pipecat-autessa-cards#readme): lets your bot ask to pay
- [`pipecat-autessa-phone`](https://github.com/Autessa-Inc/pipecat-autessa/tree/main/packages/pipecat-autessa-phone#readme): answers an Autessa phone number with your bot

Import from each package, for example `from pipecat_autessa_firewall import AutessaFirewallProcessor`. If you need only one, install just that one. Needs Pipecat 1.15 or later.

## License

Apache License 2.0.
