# apps/finance/howto.py
"""
"How do I …?" answers for Ask your books — step-by-step guides to every creating / recording job in Finance.

The steps use the exact labels on the screens. Each guide also names the page(s) to open; the Ask screen shows
those as buttons. Works offline (no AI needed) and is checked before the books are searched, so a question like
"how do I make a payment voucher" gets the steps, not a list of payments.

Paths are relative to the Finance base (/manager/finance or /employee/finance).
"""
import re

# (key, category, title, keywords, steps, tips, [(button label, path)])
#   keywords: lower-case words / phrases; the guide with the most matches wins.
GUIDES = [
    # ── Vouchers ──────────────────────────────────────────────────────────────
    ('payment', 'Vouchers', 'Record a payment (Payment voucher, F5)',
     ['payment voucher', 'payment', 'pay', 'paid', 'f5', 'pay supplier', 'pay rent', 'pay salary', 'pay a bill'],
     ['Open **Vouchers → Payment (F5)** (or press **F5** on any Finance page).',
      'Set the **Date**. In **Paid from**, pick the cash or bank account the money left.',
      'Choose the **Mode** (NEFT, cheque, UPI …) and type the UTR / cheque number in the reference.',
      'Under **Paid to**, pick the ledger — a supplier, an expense such as Rent, or TDS payable — and type the **Amount**. Press **Alt+N** to add more lines.',
      'Paying a supplier\'s bill? In the **Bill** column choose **Agst Ref** and pick the pending bill, so it shows as paid. Paying before the bill arrives? Choose **Advance**.',
      'Write a short **Narration** (what the payment was for) and check the box **What will be posted to the ledgers**.',
      'Press **Save & post** (**Ctrl+Enter**). Big payments show **Save & send for approval** — an approver then posts it. **Save draft** (**Ctrl+S**) keeps it for later.'],
     ['Cash payments above the daily cash limit are refused — pay by bank.',
      'A ledger that does not exist yet? Press **Alt+C** inside the voucher to create it without leaving the screen.'],
     [('New payment', 'vouchers/new/payment')]),

    ('receipt', 'Vouchers', 'Record money received (Receipt voucher, F6)',
     ['receipt voucher', 'receipt', 'received', 'receive', 'customer paid', 'money in', 'f6', 'payment from customer'],
     ['Open **Vouchers → Receipt (F6)** (or press **F6**).',
      'In **Received into**, pick the bank or cash account the money came into, and set the **Date**.',
      'Choose the **Mode** and type the UTR / cheque number.',
      'Under **Received from**, pick the customer (or other ledger) and type the **Amount**.',
      'In the **Bill** column choose **Agst Ref** and pick the invoice being paid. Money received before invoicing → **Advance**.',
      'Add a **Narration**, then **Save & post** (**Ctrl+Enter**).'],
     ['Receipts settle invoices bill-by-bill, so **Receivables & Payables** shows exactly what is still pending.',
      'Money from a proforma in the ERP is booked automatically — see **ERP postings**.'],
     [('New receipt', 'vouchers/new/receipt')]),

    ('contra', 'Vouchers', 'Move money between cash and bank (Contra, F4)',
     ['contra', 'transfer', 'deposit cash', 'withdraw', 'cash withdrawal', 'bank to bank', 'cash to bank', 'f4'],
     ['Open **Vouchers → Contra (F4)**.',
      'In **Transfer from**, pick the cash or bank account the money leaves.',
      'Under **Transfer to**, pick the account it goes into and type the **Amount**.',
      'Add a **Narration** (e.g. "Cash deposited at HDFC"), then **Save & post**.'],
     ['Contra is only for cash ↔ bank and bank ↔ bank. Paying a person or expense is a Payment.'],
     [('New contra', 'vouchers/new/contra')]),

    ('journal', 'Vouchers', 'Pass a journal entry (Journal, F7)',
     ['journal', 'jv', 'adjustment', 'provision', 'accrual', 'rectification', 'transfer between ledgers', 'f7'],
     ['Open **Vouchers → Journal (F7)**.',
      'Set the **Date**. In **Debit & credit lines**, pick a ledger, choose **Dr / Cr** and type the amount. Press **Alt+N** for more lines.',
      'The debit total must equal the credit total — the screen shows the difference until it balances.',
      'For a month-end provision that should undo itself, fill **Reverse automatically on** (e.g. the 1st of next month).',
      'Add a **Narration** explaining the adjustment, then **Save & post** (journals usually go for approval).'],
     ['Cash and bank ledgers cannot be used in a journal — use Payment, Receipt or Contra.'],
     [('New journal', 'vouchers/new/journal')]),

    ('sales', 'Vouchers', 'Make a sales invoice (Sales, F8)',
     ['sales invoice', 'sales voucher', 'sale', 'sell', 'invoice', 'bill a customer', 'f8', 'gst invoice'],
     ['Open **Vouchers → Sales (F8)**.',
      'Pick the **Customer**. Type the **Invoice no.** and **Invoice date**; the **Due date** fills from the customer\'s credit days.',
      'In **Lines**, pick the **Sales / income ledger**, then **Description**, **HSN / SAC**, **Qty**, **Unit**, **Rate** — the **Amount** works itself out — and the **GST %**.',
      'GST splits by itself: CGST + SGST for your own state, IGST when **Inter-state supply (IGST)** is ticked (it ticks itself from the customer\'s state).',
      'Leave **Round off to nearest rupee** ticked, check the **Invoice total**, then **Save & post**.'],
     ['Invoices made in **Logistics** are booked here automatically when they are confirmed — do not enter them again.',
      'After posting, open the voucher for the e-invoice / e-way bill and printing.'],
     [('New sales invoice', 'vouchers/new/sales')]),

    ('purchase', 'Vouchers', 'Record a supplier bill (Purchase, F9)',
     ['purchase voucher', 'purchase', 'supplier bill', 'vendor bill', 'bought', 'buy', 'f9', 'purchase invoice'],
     ['Open **Vouchers → Purchase (F9)**.',
      'Pick the **Supplier**, type the **Supplier bill no.** and **Bill date**.',
      'In **Lines**, pick the **Purchase / expense ledger**, then description, HSN, qty, rate (or just the amount) and the **GST %**.',
      'If the supplier has a TDS section, **Deduct TDS** is filled in for you — check the rate and amount.',
      'Check the total against the paper bill and press **Save & post**. Attach the bill with **Attachment**.'],
     ['Bills approved in **Purchase** (ERP) are booked automatically — see **ERP postings**.',
      'Have a PDF or photo of the bill? **Scan a bill (AI)** fills this screen for you.'],
     [('New purchase', 'vouchers/new/purchase'), ('Scan a bill', 'capture')]),

    ('expense', 'Vouchers', 'Record an expense paid on the spot (Expense, Alt+F5)',
     ['expense voucher', 'expense', 'petty', 'small expense', 'paid expense', 'alt+f5', 'conveyance', 'tea', 'courier'],
     ['Open **Vouchers → Expense** (or **Alt+F5**).',
      'In **Paid from**, pick the cash / bank account (or the supplier if it is on credit).',
      'Type the **Bill no.** (required) or attach the bill.',
      'In **Lines**, pick the **Expense ledger** (e.g. Travelling & Conveyance), the amount and GST % if the bill has GST.',
      'Press **Save & post**.'],
     ['Every expense needs a bill number or an attached bill — that is what auditors check.'],
     [('New expense', 'vouchers/new/expense')]),

    ('credit_note', 'Vouchers', 'Make a credit note (sales return / discount, Ctrl+F8)',
     ['credit note', 'sales return', 'customer return', 'discount to customer', 'ctrl+f8', 'goods returned by customer'],
     ['Open **Vouchers** and press **Ctrl+F8** (or start a voucher and choose **Credit Note** in **Voucher type**).',
      'Pick the **Customer** and type the **Credit note no.**',
      'In **Against bill**, pick the invoice it reduces (or leave **On account**).',
      'In **Lines**, pick the **Sales return / discount ledger**, the amount and the GST % of the original invoice.',
      'Press **Save & post** (credit notes go for approval).'],
     [], [('New credit note', 'vouchers/new/credit_note')]),

    ('debit_note', 'Vouchers', 'Make a debit note (purchase return, Ctrl+F9)',
     ['debit note', 'purchase return', 'return to supplier', 'goods returned to supplier', 'ctrl+f9', 'short supply claim'],
     ['Press **Ctrl+F9** on a Finance page (or choose **Debit Note** in **Voucher type**).',
      'Pick the **Supplier** and type the **Debit note no.**',
      'In **Against bill**, pick the supplier bill it reduces (or **On account**).',
      'In **Lines**, pick the **Purchase return ledger**, the amount and GST %.',
      'Press **Save & post**.'],
     [], [('New debit note', 'vouchers/new/debit_note')]),

    ('approve', 'Vouchers', 'Approve, reject or post a voucher waiting for approval',
     ['approve', 'approval', 'reject', 'pending approval', 'waiting for approval', 'authorise', 'authorize'],
     ['Open **Vouchers → Day Book / All Vouchers** and filter by status **Pending approval** (the Dashboard also lists them).',
      'Open the voucher and check the lines, narration and attachment.',
      'Press **Approve & post** — or **Approve step 2** when there are several approval steps.',
      'To send it back, press **Reject** and give the reason; the person who entered it sees it, fixes it and sends it again.'],
     ['Nobody can approve a voucher they entered themselves.', 'Who approves what is set in **Finance Settings → Approval rules**.'],
     [('Day Book', 'vouchers')]),

    ('cancel_voucher', 'Vouchers', 'Edit, delete or cancel a voucher',
     ['cancel voucher', 'cancel', 'delete voucher', 'edit voucher', 'wrong entry', 'mistake', 'reverse', 'undo', 'correct a voucher'],
     ['Open the voucher from **Day Book / All Vouchers**.',
      '**Draft or rejected**: press **Edit**, correct it and post again — or **Delete draft**.',
      '**Posted**: posted vouchers are never edited or deleted. Press **Cancel voucher** and give a reason — a reversal voucher is posted that exactly undoes it.',
      'Then enter the correct voucher again (tip: **Duplicate** copies it so you only fix what was wrong).'],
     ['A bill that has a payment settled against it cannot be cancelled until that payment is cancelled first.',
      'Entries in a closed month need the month reopened in **Finance Settings → Financial years & periods**.'],
     [('Day Book', 'vouchers')]),

    ('capture', 'Vouchers', 'Scan a supplier bill with AI',
     ['scan', 'upload bill', 'photo of bill', 'pdf bill', 'ai bill', 'capture', 'read bill'],
     ['Open **Vouchers → Scan a bill (AI)**.',
      'Upload the bill (PDF or photo). It is read and the **Bill details** fill in: supplier, bill number, date, lines and GST.',
      'Check every field (fix anything in yellow), choose the **Voucher type** (Purchase or Expense).',
      'Create the draft, then **Open it** and press **Save & post**.'],
     ['Without AI switched on, PDFs with text are still read; photos need AI (Finance Settings → Automation & AI).'],
     [('Scan a bill', 'capture')]),

    ('recurring', 'Vouchers', 'Set up a recurring entry (rent, salary, EMI)',
     ['recurring', 'repeat', 'every month', 'monthly entry', 'standing', 'emi', 'auto reverse', 'reversing', 'rent every month', 'automatic entry'],
     ['Enter and post the voucher once (e.g. this month\'s rent).',
      'Open it and press **Make recurring**. Give it a **Name**, choose **Repeats** (monthly…), **On day** and the **First run**; **Stop after** is optional.',
      'Press **Create schedule**. It now posts itself on the day (normal approval rules apply).',
      'See or stop schedules in **Vouchers → Recurring & reversing**.'],
     ['Accruals: on a Journal, fill **Reverse automatically on** instead.'],
     [('Recurring & reversing', 'recurring')]),

    # ── Masters ───────────────────────────────────────────────────────────────
    ('ledger', 'Masters', 'Create a ledger (account)',
     ['create ledger', 'new ledger', 'ledger', 'account', 'add account', 'create account', 'open an account', 'head of account', 'alt+c'],
     ['Open **Chart of Accounts** and press **New ledger** (or **Alt+C**, also inside any voucher).',
      'Type the **Ledger name** and choose **Under group** — this decides what it is: Bank Accounts, Sundry Debtors (customer), Sundry Creditors (supplier), Indirect Expenses, Sales Accounts …',
      'Fill what the screen asks for that group: GSTIN, PAN and **State** for parties; bank details for banks; **Tax type** for GST / TDS ledgers.',
      'Opening balance: only if the account had a balance on the day the books begin — type the **Opening balance** and pick the **Opening side** (Dr / Cr).',
      'Press **Create ledger**.'],
     ['ERP customers and vendors get their ledgers automatically — no need to create them here.',
      'A ledger already used in vouchers cannot be deleted; mark it inactive instead.'],
     [('Chart of Accounts', 'ledgers')]),

    ('party_ledger', 'Masters', 'Create a customer or supplier ledger',
     ['customer ledger', 'supplier ledger', 'vendor ledger', 'party', 'debtor', 'creditor', 'new customer', 'new supplier', 'add customer', 'add supplier'],
     ['Customers / vendors made in the ERP (Sales or Vendors module) appear here by themselves — check **Chart of Accounts** first.',
      'Otherwise open **Chart of Accounts → New ledger**. Name it and choose **Under group**: **Sundry Debtors** (customer) or **Sundry Creditors** (supplier).',
      'Fill **GSTIN**, **PAN**, **State** (decides CGST/SGST or IGST), **Credit days**, contact and address.',
      'Keep **Track bill-by-bill** ticked. Customers: optional **Credit limit**. Suppliers: **MSME supplier**, **TDS section**, and bank details for payment runs.',
      'Press **Create ledger**.'],
     ['Name the ledger exactly as on the GST certificate — GST returns match on GSTIN and name.'],
     [('Chart of Accounts', 'ledgers')]),

    ('bank_ledger', 'Masters', 'Add a bank account',
     ['bank account', 'add bank', 'new bank', 'bank ledger', 'current account', 'overdraft', 'cc account'],
     ['Open **Chart of Accounts → New ledger**.',
      'Name it like "HDFC Bank — Current A/c" and choose **Under group: Bank Accounts** (overdraft / cash-credit: **Bank OD A/c** if listed).',
      'Fill **Bank name**, **Account number**, **IFSC** and **Branch**.',
      'If the bank already had money on the books-begin date, type the **Opening balance** (Dr).',
      'Press **Create ledger**. It now appears in Payment, Receipt, Contra and Bank reconciliation.'],
     [], [('Chart of Accounts', 'ledgers'), ('Bank reconciliation', 'banking')]),

    ('group', 'Masters', 'Create a group',
     ['create group', 'new group', 'group', 'sub group', 'subgroup', 'category of ledgers', 'organise ledgers', 'organize ledgers'],
     ['Open **Chart of Accounts** and press **New group**.',
      'Type the **Group name** (e.g. "Factory Expenses").',
      'In **Under**, pick the parent group it belongs to (e.g. Indirect Expenses or Direct Expenses). The parent decides where it shows in Profit & Loss / Balance Sheet.',
      'Press **Create group**. New ledgers can now be put **Under** it.'],
     ['The 28 standard groups (Tally\'s) are fixed; your own groups sit beneath them.',
      'A group with ledgers in it cannot be deleted — move the ledgers first.'],
     [('Chart of Accounts', 'ledgers')]),

    ('cost_centre', 'Masters', 'Create a cost centre',
     ['cost centre', 'cost center', 'department cost', 'plant', 'division cost'],
     ['Open **Finance Settings → Cost centres**.',
      'Type the name (e.g. "Plant 2", "Sales", "Admin") and press **Add**.',
      'Pick it in the **Cost centre** column of a voucher line. To make it compulsory for a ledger, tick it on that ledger.'],
     ['For several ways of slicing (department and project together) use **Analysis tags** instead.'],
     [('Cost centres', 'settings?tab=cost-centres')]),

    ('tags', 'Masters', 'Create analysis tags (department, project, plant)',
     ['tag', 'tags', 'analysis tag', 'department', 'project', 'dimension', 'profit by department'],
     ['Open **Finance Settings → Analysis tags**.',
      'Under **Add a tag type**, type the name (e.g. "Department") and choose where it **Must be filled on** (e.g. expense lines), then add it.',
      'Press **Add value** to add each value (Sales, Production, Admin …).',
      'Vouchers now show a box for the tag; reports **Profit & Loss by tag** show results per value.'],
     [], [('Analysis tags', 'settings?tab=tags'), ('Profit & Loss by tag', 'reports/tags')]),

    ('branch', 'Masters', 'Add a branch / extra GSTIN',
     ['branch', 'gstin', 'another state', 'second gstin', 'location', 'division'],
     ['Open **Finance Settings → Branches & GSTINs** and press **Add branch**.',
      'Type the **Name**, a short **Code (2–3 letters)**, its **GSTIN** (if registered separately), **State** and address.',
      'Save. Vouchers now have a **Branch** box; a branch with its own GSTIN gets its own invoice numbers and its own GST returns.'],
     [], [('Branches & GSTINs', 'settings?tab=branches')]),

    ('currency', 'Masters', 'Add a foreign currency (USD, EUR …)',
     ['currency', 'foreign currency', 'usd', 'euro', 'dollar', 'exchange rate', 'forex', 'export'],
     ['Open **Finance Settings → Currencies** and add the currency with today\'s rate.',
      'On a party or bank ledger kept in that currency, set **Account currency**.',
      'In a voucher, pick the **Currency** and type the rate (₹ per unit) — amounts are typed in that currency and rupees are worked out.',
      'At month-end, use **Post revaluation** to book the exchange gain / loss.'],
     [], [('Currencies', 'settings?tab=currencies')]),

    ('stock_item', 'Masters', 'Create a stock item or godown',
     ['stock item', 'item', 'product', 'godown', 'warehouse', 'inventory item', 'stock'],
     ['ERP companies keep stock in the **Inventory** module of the ERP — use that for items and stores.',
      'Finance\'s own stock (only if switched on in Finance Settings → Automation & AI → Inventory): open **Inventory → Stock items → New item**.',
      'Fill **Name**, **Unit (GST UQC)**, **HSN / SAC**, **GST rate %**, rates and the **Purchase ledger** / **Sales ledger**; opening quantity and value if any.',
      'Godowns: **Inventory → Godowns**. Then pick the stock item in invoice lines.'],
     ['Month-end stock value is booked from **Inventory → Month-end valuation**.'],
     [('Inventory', 'inventory')]),

    ('asset', 'Masters', 'Add a fixed asset and charge depreciation',
     ['fixed asset', 'asset', 'machine', 'depreciation', 'vehicle', 'computer purchase', 'furniture'],
     ['Open **Fixed Assets**. First time: press **Create standard categories**.',
      'Press **Add asset**: **Asset name**, **Category**, **Bought on**, **Put to use on**, **Cost (₹)**, **Supplier** and **Invoice no.** Save.',
      'Each month (or at year end) open **Run depreciation**, pick **Up to** and press the button — one journal books it.',
      'Selling or scrapping: open the asset and press **Sell / scrap**.'],
     [], [('Fixed Assets', 'assets')]),

    ('budget', 'Masters', 'Create a budget',
     ['budget', 'target', 'plan', 'forecast budget'],
     ['Open **Budgets** and press **New budget**. Name it and pick the **Financial year** (and **Cost centre** if needed).',
      'Type monthly amounts against income and expense ledgers — **Spread** splits a yearly figure over 12 months, **Copy last year + %** starts from actuals.',
      'Save. Reports then show budget vs actual and where you are over or under.'],
     [], [('Budgets', 'budgets')]),

    ('opening', 'Masters', 'Enter opening balances',
     ['opening balance', 'opening', 'starting balance', 'migrate', 'carry forward', 'previous balance'],
     ['Check **Finance Settings → General → Books begin from**.',
      'For each bank, cash, loan, capital, fixed asset and party ledger, open it in **Chart of Accounts**, press edit, and fill **Opening balance** and **Opening side** (Dr for assets / customers, Cr for liabilities / suppliers).',
      'Customer and supplier dues: better to enter each unpaid bill as an opening bill so ageing works.',
      'Check **Trial Balance** — the opening column must balance (difference = 0).'],
     ['Coming from Tally? **Finance Settings → Import data** brings ledgers and vouchers in one go.'],
     [('Chart of Accounts', 'ledgers'), ('Trial Balance', 'reports/trial-balance')]),

    # ── Banking & payments ────────────────────────────────────────────────────
    ('bank_reco', 'Banking', 'Reconcile the bank (BRS)',
     ['reconcile', 'reconciliation', 'brs', 'bank statement', 'match bank', 'import statement'],
     ['Download the statement from net banking (CSV / Excel).',
      'Open **Banking & payments → Bank Reconciliation**, pick the bank and press **Import statement (CSV / Excel)**.',
      'Most lines match themselves. For the rest: tick and **Match**, or book the missing entry (bank charges, interest) with **Book to ledger**.',
      'Add **Bank rules** for repeating lines (e.g. "CHRG" → Bank Charges).',
      'Open the **Reconciliation statement (BRS)** tab and print it.'],
     ['**Bank feeds** can pick up statements by themselves every hour.'],
     [('Bank reconciliation', 'banking'), ('Bank feeds', 'bank-feeds')]),

    ('cheque', 'Banking', 'Print a cheque / add a cheque book',
     ['cheque', 'check book', 'print cheque', 'cheque book', 'cheque register'],
     ['Open **Banking & payments → Cheques & bank payments → Cheque books & layout** and press **Add book** (bank, **First leaf no.**, **Last leaf no.**).',
      'Set the layout in mm and press **Test print** on a plain sheet until it lines up.',
      'Make the Payment voucher (Mode: Cheque), open it and choose **Write & print cheque**.',
      'Track issued / cleared / spoilt leaves in the **Cheque register**.'],
     [], [('Cheques & bank payments', 'payments')]),

    ('payment_run', 'Banking', 'Pay many suppliers at once (payment run / bank file)',
     ['payment run', 'bulk payment', 'bank file', 'upload file', 'pay many suppliers', 'pay suppliers'],
     ['Open **Cheques & bank payments → Pay suppliers**. Pick **From bank** and **Bills due by**.',
      'Tick the bills to pay (or **Tick everything due**) and confirm.',
      'Press **Make payment vouchers** — one Payment voucher per supplier, settling their bills.',
      'Download the **Bank upload file** and upload it in net banking. Then **Mark paid**.'],
     ['Suppliers need bank details on their ledger (account number and IFSC).'],
     [('Cheques & bank payments', 'payments')]),

    ('collections', 'Banking', 'Chase customers and send payment reminders',
     ['remind', 'reminder', 'payment reminder', 'chase', 'collections', 'overdue', 'follow up', 'whatsapp', 'interest on late payment'],
     ['Open **Collections**. **Who to chase** ranks customers by money overdue.',
      'Press **Remind**, choose the tone (**Friendly**, **Firm**, **Final**) and send by **E-mail** or **WhatsApp** — the message has the bill list and a UPI link.',
      'Note what they said with **Log call** and their promised date.',
      'Charge interest on late bills from **Interest on overdue**; set limits in **Credit limits**.'],
     [], [('Collections', 'collections')]),

    # ── GST & TDS ─────────────────────────────────────────────────────────────
    ('gst_return', 'GST & TDS', 'Prepare GSTR-1 / GSTR-3B',
     ['gstr', 'gstr-1', 'gstr1', 'gstr-3b', 'gstr3b', 'gst return', 'file gst', 'gst filing'],
     ['Open **GST & TDS → GST returns & e-invoice**, pick the **Return period** (and GSTIN if you have branches).',
      'Press **Prepare**. Fix anything under **Fix before filing** (missing GSTIN, HSN, state).',
      'Download the **Portal JSON** (or Excel) and upload it on the GST portal.',
      'After filing, press **Mark as filed** and type the **ARN** — that month is then locked against changes.',
      'For input credit, upload GSTR-2B in the 2B tab to see what matches.'],
     [], [('GST', 'tax/gst')]),

    ('einvoice', 'GST & TDS', 'Make an e-invoice / e-way bill',
     ['e-invoice', 'einvoice', 'irn', 'e-way', 'eway', 'e way bill', 'qr code'],
     ['Invoices from **Logistics** (ERP): make the e-invoice and e-way bill in **Logistics → Invoices** — Finance will not make a second IRN.',
      'Invoices entered in Finance: open the posted Sales voucher and press **E-invoice** (direct connection) — or download the JSON from **GST → E-invoice & e-way bill**, upload it on the IRP and paste back the IRN.',
      'For the e-way bill, fill transporter, **Vehicle no.** and **Distance (km)**, then **E-way bill**.'],
     ['The direct connection is set in **Finance Settings → Automation & AI** (practice mode is available).'],
     [('GST', 'tax/gst')]),

    ('tds', 'GST & TDS', 'Deduct and deposit TDS',
     ['tds', 'tds challan', 'deposit tds', '26q', 'tcs', 'tax deducted', '194c', '194j'],
     ['Set the **TDS section** on each supplier\'s ledger (e.g. 194C contractors, 194J professionals).',
      'On their bills, TDS is worked out automatically (thresholds included) and recorded.',
      'By the 7th of next month: **GST & TDS → TDS / TCS → To deposit**, pay on the bank site, then **Record deposit** with **BSR code**, **Challan serial no.** and **Deposit date**.',
      'Quarterly: **Quarterly return** tab → **Excel for the RPU** for the 26Q return.'],
     [], [('TDS / TCS', 'tax/tds')]),

    # ── Month-end & year-end ──────────────────────────────────────────────────
    ('month_close', 'Month-end', 'Close a month',
     ['close month', 'close the month', 'closing the month', 'month close', 'month end', 'month-end', 'lock month', 'lock the month', 'close the books'],
     ['Open **Month-end close** and pick the month.',
      'Work down the checklist — it ticks itself as things get done (bank reconciled, depreciation, stock, GST, no pending approvals). Add your own steps with **Add step**.',
      'When the critical steps are green, press **Lock**. Nobody can then post or change entries in that month.'],
     ['A locked month can be reopened by a manager in **Finance Settings → Financial years & periods** (it is recorded).'],
     [('Month-end close', 'close')]),

    ('stock_valuation', 'Month-end', 'Book closing stock at month-end',
     ['closing stock', 'stock valuation', 'stock value', 'value stock', 'inventory valuation'],
     ['Open **Inventory → Month-end valuation** and set **Value stock as on** (last day of the month).',
      'It shows the stock value (ERP companies: from the ERP Inventory module), what the books show, and the **Journal needed**.',
      'Press **Post the stock journal**.'],
     [], [('Month-end valuation', 'inventory?tab=valuation')]),

    ('year', 'Month-end', 'Open the next financial year / close a year',
     ['financial year', 'new year', 'next year', 'year end', 'close year', 'fy'],
     ['Open **Finance Settings → Financial years & periods**.',
      'Press **Open next financial year** before you need to enter April vouchers.',
      'After the audit, press **Close year** — balances carry forward and the year is locked. **Reopen year** if needed.'],
     [], [('Financial years', 'settings?tab=years')]),

    # ── Reports ───────────────────────────────────────────────────────────────
    ('reports', 'Reports', 'See Trial Balance, Profit & Loss or Balance Sheet',
     ['trial balance', 'profit and loss', 'p&l', 'balance sheet', 'report', 'statement', 'cash flow', 'schedule iii'],
     ['Open **Finance Reports** and pick the report (Trial Balance, Profit & Loss, Balance Sheet, Cash Flow, Schedule III …).',
      'Choose the dates (presets: This month, Last FY end …) and, if needed, a branch or tag.',
      'Click any figure to drill into the ledger and its vouchers. Use **Excel** or **Print** to share.'],
     [], [('Trial Balance', 'reports/trial-balance'), ('Profit & Loss', 'reports/profit-loss'), ('Balance Sheet', 'reports/balance-sheet')]),

    ('ledger_statement', 'Reports', 'See a ledger statement (account statement)',
     ['ledger statement', 'account statement', 'statement of account', 'party statement', 'transactions of'],
     ['Open **Finance Reports → Ledger Statement** (or click a ledger in Chart of Accounts).',
      'Pick the ledger and the dates. Every entry with running balance is listed; click a line to open the voucher.',
      'Use **Excel** / **Print** to send it to the party.'],
     [], [('Ledger Statement', 'ledgers/statement')]),

    ('schedule_report', 'Reports', 'Save a report and e-mail it automatically',
     ['email report', 'schedule report', 'saved report', 'report centre', 'report center', 'send report'],
     ['Open **Finance Reports → Report centre** and press **Save a view** (report, period such as "last month", branch).',
      'Edit the view and add a schedule: **How often**, **On**, **At (hour)** and **Send to** (e-mails).',
      'Press **Save schedule**. **Send now** sends a test.'],
     ['E-mail needs the mail settings in the server\'s .env.'],
     [('Report centre', 'report-centre')]),

    # ── Settings & people ─────────────────────────────────────────────────────
    ('users', 'Settings', 'Give someone access to Finance (users & roles)',
     ['user', 'access', 'role', 'permission', 'give access', 'add person', 'accountant access', 'login'],
     ['Open **Finance Settings → Users & roles**.',
      'ERP users are listed already. Pick a person and set the **Role** (Administrator, Finance Manager, Accountant, Data Entry, Approver, Auditor, No Access).',
      'Optional: **Limits** (**Can post vouchers up to**, **Can approve up to**, **Voucher types allowed**, **Access until**).',
      'New person who is not in the ERP: **Add person** with **Username**, **Full name** and **First password**.'],
     ['ERP employees start with **No Access**; the default can be changed in **ERP postings → Settings**.'],
     [('Users & roles', 'settings?tab=users')]),

    ('approval_rules', 'Settings', 'Set who approves what (approval rules)',
     ['approval rule', 'approval limit', 'who approves', 'maker checker', 'second approval'],
     ['Open **Finance Settings → Approval rules**.',
      'For each voucher type, switch **Approval** on and set **Step 1 from (₹)** — vouchers at or above it wait for an approver.',
      'Need a second approver above a bigger amount? Use **Further steps (second approver …)** and pick an **Approver role** or **Approver person**.'],
     [], [('Approval rules', 'settings?tab=approvals')]),

    ('setup', 'Settings', 'Set up Finance for the company',
     ['set up finance', 'setup finance', 'start finance', 'initialise', 'initialize', 'first time', 'company details', 'gst state', 'start using'],
     ['Open the Finance **Dashboard** — if Finance is not set up you see **Set up Finance for this company**.',
      'Fill **Company GST state**, **Company GSTIN** and **Books begin from**, then set it up.',
      'Then: **Finance Settings → Company details** (address for invoices), add bank ledgers, enter opening balances.',
      'In the ERP, every customer and vendor gets a ledger at once, and waiting ERP documents are posted.'],
     [], [('Finance Settings', 'settings')]),

    ('import', 'Settings', 'Import data from Tally or Excel',
     ['import', 'tally', 'excel import', 'upload ledgers', 'migrate from tally'],
     ['In Tally, export masters / day book as XML (or use the Excel template from the import screen).',
      'Open **Finance Settings → Import data**, upload the file and check the preview.',
      'Press **Import now**. Nothing is imported twice if you run it again.'],
     [], [('Import data', 'settings?tab=import')]),

    ('erp_postings', 'ERP', 'Fix an ERP document that did not post',
     ['erp', 'not posted', 'erp posting', 'invoice not in books', 'retry', 'needs attention', 'logistics invoice', 'purchase bill not showing'],
     ['Open **ERP postings**. Filter **Needs attention** or **Draft — check & post**.',
      'Read the reason on the line (e.g. receipts bank not chosen, month closed, ledger missing) and fix it.',
      'Press **Retry** (or **Post** for a draft). **Retry all** does every waiting line.',
      'Earlier ERP documents not in the books yet: **Bring in earlier documents**.'],
     ['ERP invoices, vendor bills, PO advances and proforma payments post themselves — never enter them again by hand.'],
     [('ERP postings', 'erp-link')]),

    ('api', 'Settings', 'Connect another program (API key / webhook)',
     ['api', 'api key', 'webhook', 'integration', 'connect software', 'developer'],
     ['Open **Settings → API & webhooks** and press **New key**: name it, choose **Works with the rights of** (a role), optional **Only from these IP addresses** and **Expires on**.',
      'Press **Make key** and copy it now — it is shown only once.',
      'For webhooks press **New webhook**, give the **Address (URL)** and pick **Tell me when** (e.g. voucher posted).'],
     [], [('API & webhooks', 'developer')]),
]

HOWTO_WORDS = re.compile(r'\b(how|steps?|procedure|process|guide|where (do|can|to)|can i|way to|help me|teach|show me how|'
                         r'create|make|add|record|enter|post|book|set ?up|new|open|start|prepare|file|deposit|print|import|'
                         r'give|pass|issue|generate|raise)\b')
DATA_WORDS = re.compile(r'\b(how much|how many|balance|owe|owes|total|top|biggest|largest|profit this|spent|spend on|'
                        r'payable for|forecast|risk)\b')


def _score(q, keywords):
    score = 0
    for k in keywords:
        if re.search(r'(?<![a-z])' + re.escape(k) + r'(?![a-z])', q):
            score += 1 + len(k) // 4            # longer, more specific phrases count more ("e-invoice" beats "invoice")
    return score


def match(question):
    """The best guide for a how-to question, or None when the question is about figures in the books."""
    q = ' ' + (question or '').lower().strip() + ' '
    if DATA_WORDS.search(q) and not re.search(r'\bhow (do|can|to|should)\b', q):
        return None
    if not HOWTO_WORDS.search(q):
        return None
    best, best_score = None, 0
    for g in GUIDES:
        s = _score(q, g[3])
        if s > best_score:
            best, best_score = g, s
    return best if best_score >= 2 else None


def is_overview(question):
    q = (question or '').lower()
    return bool(re.search(r'what can (you|i) (do|ask)|^help\??$|how (do i|to) use (this|finance|the system)|list of (guides|topics)|'
                          r'how do i (do|make) (things|entries)', q))


def answer(guide):
    key, cat, title, _kw, steps, tips, links = guide
    out = [f'**{title}**', '\n'.join(f'{i}. {s}' for i, s in enumerate(steps, start=1))]
    if tips:
        out.append('\n'.join(f'- {t}' for t in tips))
    return '\n\n'.join(out), [{'label': l, 'path': p} for l, p in links]


def overview():
    by_cat = {}
    for g in GUIDES:
        by_cat.setdefault(g[1], []).append(g[2])
    parts = ['I can walk you through any job in Finance step by step — ask "how do I …". For example:']
    for cat, titles in by_cat.items():
        parts.append(f'**{cat}**\n' + '\n'.join(f'- {t}' for t in titles[:6]))
    parts.append('I can also answer questions about your figures: cash, who owes us, profit, spending, GST, forecast.')
    return '\n\n'.join(parts)


def topics():
    """For the Ask screen's "How do I …" list: [{category, guides: [{key, title, question}]}]."""
    out = {}
    for key, cat, title, *_ in GUIDES:
        plain = re.sub(r'\s*\([^)]*\)', '', title)               # "Record a payment (Payment voucher, F5)" → "Record a payment"
        out.setdefault(cat, []).append({'key': key, 'title': title, 'question': f'How do I {plain[0].lower()}{plain[1:]}?'})
    return [{'category': c, 'guides': g} for c, g in out.items()]


def by_key(key):
    return next((g for g in GUIDES if g[0] == key), None)
