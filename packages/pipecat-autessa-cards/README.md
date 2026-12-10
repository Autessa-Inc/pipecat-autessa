# pipecat-autessa-cards

Autessa Agent Cards for [Pipecat](https://github.com/pipecat-ai/pipecat). Your voice bot can ask to
pay (a purchase, a subscription or a bill) from your company's prepaid balance. Autessa checks each
request against the card's limits and your rules, and may ask a person to approve it by push
notification. The bot never gets a card number.

```python
from pipecat_autessa_cards import AutessaCardFunctions

cards = AutessaCardFunctions()
cards.register(llm)
context = LLMContext(messages, tools=cards.tools_schema())
```

> Early release (0.x): APIs may change before 1.0.

Needs Pipecat 1.15 or later; tested with v1.16.0. Maintained by Autessa.

## Quickstart

1. **Install:**

   Today, install from GitHub, Autessa packages first. The repos are private for now, so you need read access to them. Sign in first: `gh auth login`, then `gh auth setup-git`.

   ```bash
   pip install "autessa-core @ git+https://github.com/Autessa-Inc/autessa-python@ee1d934b1b671804c17448053ea91095f0481833#subdirectory=packages/autessa-core"
   pip install "autessa-cards @ git+https://github.com/Autessa-Inc/autessa-python@ee1d934b1b671804c17448053ea91095f0481833#subdirectory=packages/autessa-cards"
   pip install "pipecat-autessa-cards @ git+https://github.com/Autessa-Inc/pipecat-autessa#subdirectory=packages/pipecat-autessa-cards"
   ```

   After release: `pip install pipecat-autessa-cards`

2. **Set your key.** Use an API key with "Pay with Agent Cards". A company admin creates it in
   Settings → API keys, then picks that key on a card in Payments → Agent Cards.

   ```bash
   export AUTESSA_API_KEY="<keyId>:<secret>"
   ```

   On Windows (PowerShell):

   ```powershell
   $env:AUTESSA_API_KEY = "<keyId>:<secret>"
   ```

3. **Give your bot the functions:**

   ```python
   from pipecat_autessa_cards import AutessaCardFunctions

   cards = AutessaCardFunctions(on_request=lambda request: print(request.status))
   cards.register(llm)
   context = LLMContext(
       [{"role": "system", "content": "You order office supplies. Never read request ids aloud."}],
       tools=cards.tools_schema(),
   )
   ```

   When a caller asks for printer paper and a manager approves it on their phone, the output is:

   ```
   PENDING_APPROVAL
   APPROVED
   ```

## What the bot can call

| Function | What it does |
|---|---|
| `request_purchase` | Ask to buy something once (`merchant`, `amountCents`, `reason`, `items`). |
| `request_subscription` | Ask to start a subscription (`amountPerCycleCents`, `cadence` from `WEEKLY` to `YEARLY`). |
| `pay_bill` | Ask to pay a vendor's bill by bank transfer (`vendorId`, `amountCents`, `invoiceRef`). |
| `check_payment_request` | Wait up to `check_wait_seconds` for the approver (`requestId`). |
| `cancel_payment_request` | Withdraw a request, or end a subscription. |
| `list_payment_cards`, `card_balance` | The cards it may use, and what one can pay now. |
| `list_vendors`, `propose_vendor` | Bill-pay vendors, and suggest a new one (a person adds its bank details). |

The functions and what the bot hears are the same as in every Autessa library, for example
`Waiting for a person to approve: purchase of $42.50 at Staples. A person was asked to approve it. Request ...
Call check_payment_request with this request id to wait for the decision.` The request id comes last; tell the
bot in its instructions not to read ids aloud. While no one has answered, `check_payment_request` ends with
`It is still waiting: call check_payment_request again with the same request id.`

A bad amount, an unknown id or a refusal comes back as `Couldn't <what it tried>: <why>`. When Autessa can't be
used (the key, permissions, the server), the bot hears `Payments aren't available right now. ...` and the error
is logged.

An approved purchase has a single-use card locked to the merchant and amount. Your code (not the bot) reads
it once with `AsyncAutessaCards.card_details(request_id)`; use `on_request` to hear about approved requests.

## Options

| Option | Default | What it does |
|---|---|---|
| `api_key` | `AUTESSA_API_KEY` | The key. Or pass `cards=AsyncAutessaCards(...)`. |
| `card_id` | the key's only card | The card used when the bot doesn't name one. |
| `only` / `exclude` | all | Pick functions by name (`CARD_FUNCTION_NAMES`). |
| `check_wait_seconds` | `20` | How long `check_payment_request` waits for the approver before it answers. |
| `on_request` | `None` | Called (sync or async) with each payment request (an `AgentCardIntent`). |

`cards.register(llm)` registers every handler; `cards.handlers` and `cards.function_schemas` are there if you
register them yourself.

## Example

[`examples/cards_example.py`](examples/cards_example.py) runs a local voice bot (Whisper, Claude, Kokoro) that orders
office supplies and waits for a person's approval.

## License

Apache License 2.0. See [LICENSE](LICENSE).
