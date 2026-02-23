# UniAssist — Hostinger KVM 2 VPS Deployment Guide

## Server Architecture

Everything runs on one Hostinger KVM 2 VPS (2 vCPU, 8 GB RAM, 100 GB NVMe):

```
Internet
    │
    ▼
Nginx (port 80/443)  ← Let's Encrypt SSL (free, auto-renews)
    │
    ▼
FastAPI (port 8000, internal only)
    │
    ├──► PostgreSQL + pgvector  (Docker, internal only)
    ├──► Redis                  (Docker, internal only)
    ├──► Celery Worker          (email sync, task execution)
    └──► Celery Beat            (8 AM briefing scheduler)
```

**No AWS required.** Everything self-hosted in Docker on your VPS.

---

## RAM Budget (8 GB KVM 2)

| Service | RAM |
|---|---|
| FastAPI (2 workers) | ~300 MB |
| PostgreSQL | ~400 MB |
| Redis (capped at 512 MB) | ~100 MB |
| Celery Worker (2 concurrent) | ~300 MB |
| Celery Beat | ~150 MB |
| Nginx | ~30 MB |
| OS + buffer | ~500 MB |
| **Total used** | **~1.8 GB** |
| **Free headroom** | **~6.2 GB** |

You have plenty of room. Handles 50–150 active users comfortably.

---

## Step 1: Buy & Configure Hostinger KVM 2

1. Go to hostinger.com → VPS Hosting → KVM 2
2. **Select Singapore** data center (lowest latency for India)
3. Choose **Ubuntu 24.04** as OS
4. After purchase, note your VPS IP from hPanel

---

## Step 2: Point Your Domain to the VPS

In your domain registrar (or Hostinger DNS):
```
A record:    yourdomain.com      → YOUR_VPS_IP
A record:    www.yourdomain.com  → YOUR_VPS_IP
```
Wait 5–30 minutes for DNS to propagate before running the deploy script.

---

## Step 3: Set Up External API Credentials

Before deploying, collect these credentials:

### OpenAI
- Create account at platform.openai.com
- Generate API key → copy `OPENAI_API_KEY`

### Meta WhatsApp Cloud API
1. Go to developers.facebook.com → Create App → Business
2. Add WhatsApp product
3. Get **Phone Number ID** and **Access Token**
4. Set **Webhook URL**: `https://yourdomain.com/api/v1/webhook/whatsapp`
5. Set **Webhook Verify Token**: any string you choose (goes in `.env`)
6. Subscribe to `messages` webhook field

### Google OAuth (Gmail)
1. console.cloud.google.com → New Project → Enable Gmail API
2. Create OAuth 2.0 credentials (Web application type)
3. Authorized redirect URI: `https://yourdomain.com/api/v1/integrations/gmail/callback`
4. Copy Client ID + Secret

### Microsoft OAuth (Outlook)
1. portal.azure.com → App registrations → New registration
2. Redirect URI: `https://yourdomain.com/api/v1/integrations/outlook/callback`
3. API permissions: `Mail.Read`, `Mail.Send`, `offline_access`, `User.Read`
4. Certificates & secrets → New client secret
5. Copy Application (client) ID + Secret

---

## Step 4: Deploy (One Command)

```bash
# SSH into your VPS
ssh root@YOUR_VPS_IP

# Clone your repo
git clone https://github.com/YOUR_USERNAME/uniassist.git /opt/uniassist
cd /opt/uniassist

# Run the deploy script
chmod +x deploy.sh
./deploy.sh yourdomain.com your@email.com
```

The script automatically:
- Installs Docker, UFW firewall, fail2ban
- Creates 2 GB swap file
- Generates random secrets (SECRET_KEY, AES key, DB password)
- Issues Let's Encrypt SSL certificate
- Builds and starts all Docker services
- Runs Alembic database migrations
- Sets up daily PostgreSQL backups to `/opt/backups/`
- Creates systemd service (auto-starts on VPS reboot)

**After the script pauses**, fill in your API keys:
```bash
nano /opt/uniassist/.env
# Fill in: OPENAI_API_KEY, WHATSAPP_*, GOOGLE_*, MICROSOFT_*
# Then press ENTER to continue
```

---

## Step 5: Verify Deployment

```bash
# Check all services are running
docker compose ps

# Check API health
curl https://yourdomain.com/health

# Watch live logs
docker compose logs -f api
docker compose logs -f worker
```

Expected output from `docker compose ps`:
```
NAME          STATUS
api           Up (healthy)
postgres      Up (healthy)
redis         Up (healthy)
worker        Up
beat          Up
nginx         Up
certbot       Up
```

---

## Daily Operations

```bash
cd /opt/uniassist

# Restart a service
docker compose restart api

# View logs
docker compose logs -f api         # API logs
docker compose logs -f worker      # Celery logs
docker compose logs -f nginx       # Nginx access/error logs

# Update app (after pushing new code)
git pull origin main
docker compose build api worker beat
docker compose up -d
docker compose exec api alembic upgrade head  # if models changed

# Manual DB backup
docker compose exec postgres pg_dump -U uniassist uniassist | gzip > backup_$(date +%F).sql.gz

# Restore from backup
gunzip -c backup_2025-02-01.sql.gz | docker compose exec -T postgres psql -U uniassist uniassist
```

---

## SSL Certificate

Let's Encrypt certificates auto-renew every 12 hours via the certbot container.
To check certificate status:
```bash
docker compose exec certbot certbot certificates
```

---

## Security Checklist

- [x] Firewall: only ports 22, 80, 443 open (UFW)
- [x] fail2ban: blocks SSH brute force
- [x] PostgreSQL: not exposed to internet (Docker internal network)
- [x] Redis: password-protected, not exposed to internet
- [x] OAuth tokens: AES-256-GCM encrypted in DB
- [x] WhatsApp webhooks: HMAC-SHA256 signature validated
- [x] `.env` file: chmod 600 (root read only)
- [x] Nginx: rate limiting on all endpoints
- [x] HTTPS: enforced, HTTP redirects to HTTPS
- [x] HSTS: 2-year header

---

## Scaling Path

| Users | Plan | Monthly Cost |
|---|---|---|
| 1–150 | KVM 2 (current) | ~$7 |
| 150–400 | KVM 4 (4 vCPU, 16 GB) | ~$10 |
| 400–1000 | KVM 8 (8 vCPU, 32 GB) | ~$20 |

To upgrade: Hostinger hPanel → upgrade plan → same docker compose, no changes needed.

---

## Troubleshooting

**API not starting:**
```bash
docker compose logs api
# Common: .env missing values, DB not ready yet
```

**WhatsApp webhook 403:**
```bash
# Check WHATSAPP_WEBHOOK_VERIFY_TOKEN matches Meta console
# Check WHATSAPP_APP_SECRET is correct
docker compose logs api | grep whatsapp
```

**SSL certificate issues:**
```bash
# Domain must point to VPS IP first
# Manually request cert:
docker compose exec certbot certbot certonly --webroot -w /var/www/certbot -d yourdomain.com
docker compose restart nginx
```

**PostgreSQL migration errors:**
```bash
docker compose exec api alembic upgrade head
# Check: docker compose logs postgres
```

**Out of disk space:**
```bash
df -h
docker system prune -f          # remove unused images/containers
find /opt/backups -mtime +7 -delete  # remove old backups
