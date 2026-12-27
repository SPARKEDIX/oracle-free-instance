# Oracle Cloud Always Free - Auto Retry Instance Script

Ye script Oracle Cloud par **Always Free** instance banane ki koshish karti rehti hai, chahe
`Out of host capacity` error aaye ya na aaye. Har attempt ke baad thoda wait karke phir try karti hai
aur instance ban jaane par details save + optional Telegram/Discord notification bhejti hai.

## Kya kya chahiye (Oracle se laane wali cheezein)

Sirf ye **5 required** cheezein Oracle Console se laani hain:

| Env variable | Kya hai | Kahan milega |
|---|---|---|
| `OCI_USER_OCID` | Tumhare Oracle user ka OCID (`ocid1.user.oc1..`) | Console me top-right profile icon -> **My profile** -> User OCID (copy) |
| `OCI_TENANCY_OCID` | Tenancy ka OCID (`ocid1.tenancy.oc1..`) | **Administration -> Tenancy details** -> OCID (copy) |
| `OCI_REGION` | Tenancy ka home region identifier, e.g. `ap-mumbai-1`, `ap-hyderabad-1`, `ap-singapore-1` | Console top-right region selector. **Always Free resources sirf home region me milte hain.** |
| `OCI_FINGERPRINT` | API key ka fingerprint (`aa:bb:cc:...`) | **My profile -> API keys -> Add API key -> Generate API key pair** ke baad fingerprint copy karo |
| `OCI_PRIVATE_KEY_B64` | Downloaded private key (`.pem`) ka base64 | Neeche command se banao |

API key banate waqt:
1. Profile icon -> **My profile** -> **API keys** -> **Add API key**.
2. **Generate API key pair** select karo, private key download karo, phir **Add** click karo.
3. Jo fingerprint dikhe wo copy karo (yahi `OCI_FINGERPRINT` hai).
4. Private key file (e.g. `private-key.pem`) ko base64 me convert karo (PowerShell me):

```powershell
[Convert]::ToBase64String([IO.File]::ReadAllBytes("$HOME\Downloads\private-key.pem"))
```

Ya Python se:

```bash
python -c "import base64,pathlib; print(base64.b64encode(pathlib.Path(r'C:\Users\Kartik\Downloads\private-key.pem').read_bytes()).decode())"
```

Jo single-line base64 output aaye, wo `OCI_PRIVATE_KEY_B64=` ke aage paste kar do.

### Optional cheezein

- `OCI_COMPARTMENT_OCID` - khali chhodo to tenancy root compartment use hoga. Separate compartment chahiye to Identity -> Compartments se OCID copy karo.
- `OCI_SUBNET_OCID` - agar khali chhoda to script khud naya VCN + public subnet + Internet Gateway + security rules bana legi. Existing public subnet use karna ho to Networking -> Virtual Cloud Networks -> Subnet se OCID daalo.
- `OCI_SSH_PUBLIC_KEY` - khali chhoda to script khud SSH keypair bana ke `oracle_ssh_key.pem` + `.pub` save karegi. **Botkeep.cloud par ye file restart/redeploy par ud sakti hai**, isliye wahan apni public key paste karna better hai (private key apne paas safe rakho).
- `OCI_AVAILABILITY_DOMAIN` - khali chhodo to script saare availability domains par rotate karti hai (capacity milne ke chances zyada). Agar specific AD chahiye to wahi naam daalo.
- `OCI_IMAGE_OCID` - khali chhodo to latest compatible Ubuntu (ya fallback Oracle Linux) automatically choose hoti hai.
- `OCI_SHAPE` - default `VM.Standard.A1.Flex`. Script default **1 OCPU / 6 GB RAM** hai kyunki Mumbai jaise busy regions me chhota shape jaldi milta hai (Always Free limit: **2 OCPU / 12 GB RAM**, 1500 OCPU-hours + 9000 GB-hours per month; instance milne ke baad Oracle Console se shape 2 OCPU / 12 GB tak badha sakte ho). `OCI_OCPUS` / `OCI_MEMORY_GB` se override kar sakte ho. `VM.Standard.E2.1.Micro` bhi try kar sakte ho (up to 2 instances, 1/8 OCPU / 1 GB each; non-Flex shape par OCPUS/MEMORY ignore hote hain).
- Notifications: `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`, ya `DISCORD_WEBHOOK_URL`.

## Local par kaise chalaye

```bash
pip install -r requirements.txt

# Sirf credentials/permissions check (kuch create nahi hoga):
python oracle_free_instance.py --check

# Full run (retry loop + instance create):
python oracle_free_instance.py
```

`pip install -r requirements.txt` ke baad `.env` me required values bhar do. `--check` pehle
auth, image availability aur network read permission verify karta hai; `CHECK PASSED` aaye to
full run chala do. Full run pehle credentials check karegi, phir image/network setup karegi,
phir retry loop start karegi.

## Botkeep.cloud par kaise daale

1. Botkeep.cloud ke project/worker me **Environment Variables** me `.env` wali saari keys add karo
   (same names: `OCI_USER_OCID`, `OCI_TENANCY_OCID`, `OCI_FINGERPRINT`, `OCI_REGION`,
   `OCI_PRIVATE_KEY_B64`, etc.).
2. Install/build command: `pip install -r requirements.txt`
3. Start command: `python oracle_free_instance.py`
4. `.env` file ko git/chat me kabhi share mat karo - `.gitignore` me already ignore hai. Base64 encryption nahi hai, wo bhi secret hai.

## Script kya karti hai

- `Out of host capacity` aane par rukti nahi; har `OCI_RETRY_INTERVAL_SECONDS` (default 60s) +/- jitter ke baad phir try karti hai.
- Har attempt me next availability domain rotate karti hai (agar AD env se fix nahi kiya).
- HTTP 429 (rate limit) par longer wait, transient 5xx/network errors par retry.
- Config/auth errors (jaise galat key, `NotAuthenticated`, `NotAuthorizedOrNotFound`) par clear error ke saath exit.
- Subnet na diya ho to pehli baar VCN/subnet/IGW/security list bana leti hai; restart par same names wale resources reuse karti hai.
- `OCI_CHECK_EXISTING=true` (default) hone par same `OCI_DISPLAY_NAME` wali running instance pehle se ho to naya create nahi karti.
- Success par `oracle_instance.json` me instance OCID, public IP, shape, AD etc. save karti hai.
- SSH key vagairah kabhi log/print nahi hoti.

Useful optional settings (`.env` me already hain):

- `OCI_RETRY_INTERVAL_SECONDS=60` (40-90 recommended; bahut kam mat rakho warna Oracle rate-limit karega)
- `OCI_RETRY_JITTER_SECONDS=15`
- `OCI_MAX_ATTEMPTS=0` (0 = unlimited)
- `OCI_CHECK_EXISTING=true`
- `OCI_STATE_FILE=oracle_instance.json`
- `OCI_SSH_KEY_PATH=oracle_ssh_key.pem`
- `OCI_INGRESS_TCP_PORTS=22` (comma separated ports, e.g. `22,80,443`; ya `all`)
- `OCI_INGRESS_CIDR=0.0.0.0/0`
- `OCI_BOOT_VOLUME_GB=50`

## Common errors

- **`NotAuthenticated` / `NotAuthorizedOrNotFound`**: OCID, fingerprint, private key ya region galat hai; ya API key us user me add nahi hui. Private key usi API key ki ho jo fingerprint se match kare.
- **`OutOfHostCapacity`**: normal hai; script retry karti rahegi. Interval 40-90s rakho.
- **`LimitExceeded`**: free tier limit full hai (existing instances/volumes check karo) ya tenancy limit reached.
- **Network permission error**: API user ko VCN banane ki permission nahi hai. Either admin API key use karo, ya pehle se bana public subnet ka `OCI_SUBNET_OCID` daal do.
- **Botkeep restart par duplicate**: `OCI_CHECK_EXISTING=true` default se safe hai. Apna `OCI_DISPLAY_NAME` same rakho.

## Security note

- `.env` ko git me commit mat karo (`.gitignore` me ignored hai).
- Mujhe (ya kisi ko bhi) chat me OCID/private key/API key mat bhejo. Values seedha `.env` ya botkeep environment variables me bharo.
- Credentials leak ho jayein to Oracle Console -> My profile -> API keys se purani key delete kar ke nayi bana lo.
