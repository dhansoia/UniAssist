#!/bin/bash
# ================================================================
# UniAssist — Hostinger KVM 2 VPS Deploy Script
# Ubuntu 22.04 / 24.04
#
# Usage:
#   chmod +x deploy.sh
#   ./deploy.sh dhansoia.com dhansoia@gmail.com
# ================================================================

set -e

DOMAIN=${1:-"dhansoia.com"}
EMAIL=${2:-"dhansoia@gmail.com"}
APP_DIR="/opt/uniassist"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log()  { echo -e "${GREEN}[✓]${NC} $1"; }
warn() { echo -e "${YELLOW}[!]${NC} $1"; }
err()  { echo -e "${RED}[✗]${NC} $1"; exit 1; }

# ─── Must run as root ───
[[ $EUID -ne 0 ]] && err "Run as root: sudo ./deploy.sh"

log "Starting UniAssist deploy for domain: $DOMAIN"

# ================================================================
# 1. System Updates
# ================================================================
log "Updating system packages..."
apt-get update -qq
apt-get upgrade -y -qq

# ================================================================
# 2. Install Docker
# ================================================================
if ! command -v docker &> /dev/null; then
    log "Installing Docker..."
    curl -fsSL https://get.docker.com | sh
    systemctl enable docker
    systemctl start docker
else
    log "Docker already installed"
fi

# Docker Compose plugin
if ! docker compose version &> /dev/null; then
    log "Installing Docker Compose plugin..."
    apt-get install -y docker-compose-plugin
fi

# ================================================================
# 3. Add 2GB Swap (safety net for 8GB RAM VPS)
# ================================================================
if [ ! -f /swapfile ]; then
    log "Creating 2GB swap file..."
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
    # Tune swappiness — only use swap when really needed
    echo 'vm.swappiness=10' >> /etc/sysctl.conf
    sysctl -p
else
    log "Swap already configured"
fi

# ================================================================
# 4. UFW Firewall
# ================================================================
log "Configuring firewall..."
apt-get install -y ufw -qq
ufw --force reset
ufw default deny incoming
ufw default allow outgoing
ufw allow ssh
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable
log "Firewall configured (SSH + HTTP + HTTPS only)"

# ================================================================
# 5. Fail2ban (brute-force protection)
# ================================================================
if ! command -v fail2ban-server &> /dev/null; then
    log "Installing fail2ban..."
    apt-get install -y fail2ban -qq
    systemctl enable fail2ban
    systemctl start fail2ban
fi

# ================================================================
# 6. Clone / Update App
# ================================================================
if [ -d "$APP_DIR" ]; then
    log "Updating existing installation..."
    cd "$APP_DIR"
    git pull origin main
else
    log "Cloning repository..."
    # Replace with your actual git repo URL
    git clone https://github.com/YOUR_USERNAME/uniassist.git "$APP_DIR"
    cd "$APP_DIR"
fi

# ================================================================
# 7. Environment Setup
# ================================================================
cd "$APP_DIR"

if [ ! -f .env ]; then
    warn ".env file not found! Creating from example..."
    cp .env.example .env

    # Auto-generate secrets
    SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
    AES_KEY=$(python3 -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())")
    POSTGRES_PASS=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
    REDIS_PASS=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")

    sed -i "s|SECRET_KEY=.*|SECRET_KEY=$SECRET_KEY|" .env
    sed -i "s|AES_ENCRYPTION_KEY=.*|AES_ENCRYPTION_KEY=$AES_KEY|" .env
    sed -i "s|CHANGE_ME_strong_password_here|$POSTGRES_PASS|g" .env
    sed -i "s|CHANGE_ME_redis_password_here|$REDIS_PASS|g" .env
    sed -i "s|yourdomain.com|$DOMAIN|g" .env

    warn "============================================"
    warn ".env created with auto-generated secrets."
    warn "Fill in your API keys before proceeding:"
    warn "  nano $APP_DIR/.env"
    warn "============================================"
    echo ""
    read -p "Press ENTER after filling in .env to continue..."
fi

# Secure .env permissions
chmod 600 .env

# ================================================================
# 8. Nginx domain config
# ================================================================
log "Configuring Nginx for domain: $DOMAIN"
sed -i "s|YOUR_DOMAIN.com|$DOMAIN|g" nginx/conf.d/uniassist.conf

# ================================================================
# 9. Get SSL certificate (HTTP challenge via certbot)
# ================================================================
log "Obtaining SSL certificate for $DOMAIN..."

# Start nginx alone first (HTTP only, no SSL yet)
cat > /tmp/nginx_http_only.conf << NGINXEOF
events { worker_connections 1024; }
http {
    server {
        listen 80;
        server_name $DOMAIN www.$DOMAIN;
        location /.well-known/acme-challenge/ {
            root /var/www/certbot;
        }
        location / { return 200 'ok'; }
    }
}
NGINXEOF

# Create webroot directory
mkdir -p /tmp/certbot_webroot

# Request certificate using standalone certbot
apt-get install -y certbot -qq
certbot certonly \
    --standalone \
    --non-interactive \
    --agree-tos \
    --email "$EMAIL" \
    --domain "$DOMAIN" \
    --domain "www.$DOMAIN" \
    || warn "SSL certificate request failed. Continuing anyway (check domain DNS)."

# ================================================================
# 10. Build and Start All Services
# ================================================================
log "Building Docker images..."
docker compose build --no-cache

log "Starting all services..."
docker compose up -d

# ================================================================
# 11. Run Database Migrations
# ================================================================
log "Waiting for PostgreSQL to be ready..."
sleep 10

log "Running Alembic migrations..."
docker compose exec -T api alembic upgrade head || warn "Migration failed — run manually: docker compose exec api alembic upgrade head"

# ================================================================
# 12. Automated Backups
# ================================================================
log "Setting up automated PostgreSQL backups..."
mkdir -p /opt/backups/uniassist

cat > /etc/cron.d/uniassist-backup << 'CRONEOF'
# Daily PostgreSQL backup at 3:00 AM
0 3 * * * root cd /opt/uniassist && docker compose exec -T postgres pg_dump -U uniassist uniassist | gzip > /opt/backups/uniassist/db_$(date +\%Y\%m\%d).sql.gz 2>/dev/null
# Keep only last 14 days of backups
30 3 * * * root find /opt/backups/uniassist -name "*.sql.gz" -mtime +14 -delete 2>/dev/null
CRONEOF

# ================================================================
# 13. Systemd service (auto-restart on reboot)
# ================================================================
log "Creating systemd service for auto-start..."

cat > /etc/systemd/system/uniassist.service << SERVICEEOF
[Unit]
Description=UniAssist AI Assistant
Requires=docker.service
After=docker.service network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=$APP_DIR
ExecStart=/usr/bin/docker compose up -d
ExecStop=/usr/bin/docker compose down
TimeoutStartSec=300

[Install]
WantedBy=multi-user.target
SERVICEEOF

systemctl daemon-reload
systemctl enable uniassist
log "Systemd service created and enabled"

# ================================================================
# Done!
# ================================================================
echo ""
echo -e "${GREEN}════════════════════════════════════════${NC}"
echo -e "${GREEN}  UniAssist deployed successfully! 🎉   ${NC}"
echo -e "${GREEN}════════════════════════════════════════${NC}"
echo ""
echo "  Domain:      https://$DOMAIN"
echo "  Health:      https://$DOMAIN/health"
echo "  WA Webhook:  https://$DOMAIN/api/v1/webhook/whatsapp"
echo ""
echo "  Useful commands:"
echo "  docker compose logs -f api       # API logs"
echo "  docker compose logs -f worker    # Celery logs"
echo "  docker compose ps                # Service status"
echo "  docker compose restart api       # Restart API"
echo ""
echo -e "${YELLOW}  Next: Set WhatsApp webhook URL in Meta Developer Console${NC}"
echo -e "${YELLOW}  Webhook URL: https://$DOMAIN/api/v1/webhook/whatsapp${NC}"
echo ""
