"""Opt-in MAX-only identity foundation. No registration activation or balance changes."""
import sqlalchemy as sa
from alembic import op

revision = "072_max_only_registration"
down_revision = "071_canonical_private_media"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("users", "tg_id", existing_type=sa.BigInteger(), nullable=True)
    op.create_table(
        "canonical_account_registration_challenges",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("max_subject", sa.BigInteger, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("identity_id", sa.String(36), sa.ForeignKey("account_platform_identities.id")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("max_subject > 0", name="ck_registration_subject_positive"),
        sa.CheckConstraint("state IN ('pending','confirmed','expired','cancelled')", name="ck_registration_state"),
        sa.CheckConstraint("(state = 'confirmed') = (identity_id IS NOT NULL)", name="ck_registration_receipt_identity"),
    )
    op.create_index("uq_registration_active_actor", "canonical_account_registration_challenges",
                    ["max_subject"], unique=True, postgresql_where=sa.text("state = 'pending'"))
    op.create_index("ix_registration_subject_created", "canonical_account_registration_challenges",
                    ["max_subject", "created_at"])
    # A legacy account is never silently converted to MAX-only or vice versa.
    # Existing negative contact ID -> verified positive TG bind remains possible.
    op.execute("""
        CREATE FUNCTION guard_account_tg_identity() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path FROM CURRENT AS $$
        BEGIN
            IF (OLD.tg_id IS NULL) <> (NEW.tg_id IS NULL) THEN
                RAISE EXCEPTION 'Account platform conversion requires verified migration';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_guard_account_tg_identity BEFORE UPDATE OF tg_id ON users
        FOR EACH ROW EXECUTE FUNCTION guard_account_tg_identity();
    """)
    op.execute("""
        CREATE FUNCTION guard_max_only_initial_account() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path FROM CURRENT AS $$
        BEGIN
            IF NEW.tg_id IS NULL AND (NEW.credits <> 0 OR NEW.referral_balance <> 0
                OR NEW.referrer_id IS NOT NULL OR NEW.referrer_l2_id IS NOT NULL
                OR NEW.referrer_l3_id IS NOT NULL OR NEW.username IS NOT NULL
                OR NEW.full_name IS NOT NULL OR NEW.email IS NOT NULL OR NEW.phone IS NOT NULL
                OR NEW.password_hash IS NOT NULL OR NEW.password_set_at IS NOT NULL
                OR NEW.photo_url IS NOT NULL OR NEW.is_subscribed IS TRUE
                OR NEW.subscription_until IS NOT NULL OR NEW.last_telegram_activity_at IS NOT NULL) THEN
                RAISE EXCEPTION 'MAX-only initial account must have no grants or contact binding';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_guard_max_only_initial_account BEFORE INSERT ON users
        FOR EACH ROW EXECUTE FUNCTION guard_max_only_initial_account();
    """)
    # At commit, any surviving NULL owner must have exactly one positive MAX
    # mapping. Deferral permits atomic User + PlatformIdentity insert.
    op.execute("""
        CREATE FUNCTION check_max_only_user_identity() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path FROM CURRENT AS $$
        DECLARE owner_tg bigint; found_owner boolean; identity_count integer;
        BEGIN
            SELECT tg_id INTO owner_tg FROM users WHERE id = NEW.id FOR UPDATE;
            found_owner := FOUND;
            IF found_owner AND owner_tg IS NULL THEN
                SELECT count(*) INTO identity_count FROM account_platform_identities
                WHERE user_id = NEW.id AND platform = 'max' AND subject > 0;
                IF identity_count <> 1 THEN
                    RAISE EXCEPTION 'MAX-only account requires one verified identity';
                END IF;
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_check_max_only_user_identity
        AFTER INSERT OR UPDATE OF tg_id ON users DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION check_max_only_user_identity();
    """)
    # Changing the mapping keys of a MAX-only account would bypass the
    # conflict/merge flow. Forbid reassigning or deleting/reinserting it.
    op.execute("""
        CREATE FUNCTION guard_max_only_identity_update() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path FROM CURRENT AS $$
        BEGIN
            IF (OLD.id, OLD.platform, OLD.subject, OLD.user_id)
               IS DISTINCT FROM (NEW.id, NEW.platform, NEW.subject, NEW.user_id)
               AND EXISTS (SELECT 1 FROM users
                           WHERE id IN (OLD.user_id, NEW.user_id) AND tg_id IS NULL) THEN
                RAISE EXCEPTION 'MAX-only identity is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_guard_max_only_identity_update BEFORE UPDATE
        ON account_platform_identities FOR EACH ROW EXECUTE FUNCTION guard_max_only_identity_update();
    """)
    op.execute("""
        CREATE FUNCTION guard_max_only_identity_delete() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path FROM CURRENT AS $$
        DECLARE owner_tg bigint;
        BEGIN
            SELECT tg_id INTO owner_tg FROM users WHERE id = OLD.user_id FOR UPDATE;
            IF FOUND AND owner_tg IS NULL THEN
                RAISE EXCEPTION 'Retain MAX-only identity of surviving account';
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_guard_max_only_identity_delete
        AFTER DELETE ON account_platform_identities DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION guard_max_only_identity_delete();
    """)


    op.execute("""
        CREATE FUNCTION check_registration_confirmed_receipt() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path FROM CURRENT AS $$
        BEGIN
            IF NEW.state = 'confirmed' AND NOT EXISTS (
                SELECT 1 FROM account_platform_identities m JOIN users u ON u.id = m.user_id
                WHERE m.id = NEW.identity_id AND m.platform = 'max'
                    AND m.subject = NEW.max_subject AND u.tg_id IS NULL
            ) THEN
                RAISE EXCEPTION 'Registration receipt requires matching MAX-only identity';
            END IF;
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER trg_check_registration_confirmed_receipt
        AFTER INSERT OR UPDATE ON canonical_account_registration_challenges
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION check_registration_confirmed_receipt();
    """)
    op.execute("""
        CREATE FUNCTION preserve_registration_receipt() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path FROM CURRENT AS $$
        BEGIN
            IF OLD.state = 'confirmed' AND (OLD.id, OLD.max_subject, OLD.state, OLD.identity_id)
               IS DISTINCT FROM (NEW.id, NEW.max_subject, NEW.state, NEW.identity_id) THEN
                RAISE EXCEPTION 'Confirmed registration receipt is immutable';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_preserve_registration_receipt BEFORE UPDATE
        ON canonical_account_registration_challenges FOR EACH ROW
        EXECUTE FUNCTION preserve_registration_receipt();
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM users WHERE tg_id IS NULL)
               OR EXISTS (SELECT 1 FROM canonical_account_registration_challenges WHERE state = 'confirmed') THEN
                RAISE EXCEPTION 'Retain MAX-only identities; disable registration instead';
            END IF;
        END $$;
    """)
    op.execute("DROP TRIGGER trg_preserve_registration_receipt ON canonical_account_registration_challenges")
    op.execute("DROP FUNCTION preserve_registration_receipt()")
    op.execute("DROP TRIGGER trg_check_registration_confirmed_receipt ON canonical_account_registration_challenges")
    op.execute("DROP FUNCTION check_registration_confirmed_receipt()")
    op.execute("DROP TRIGGER trg_guard_max_only_identity_delete ON account_platform_identities")
    op.execute("DROP FUNCTION guard_max_only_identity_delete()")
    op.execute("DROP TRIGGER trg_guard_max_only_identity_update ON account_platform_identities")
    op.execute("DROP FUNCTION guard_max_only_identity_update()")
    op.execute("DROP TRIGGER trg_check_max_only_user_identity ON users")
    op.execute("DROP FUNCTION check_max_only_user_identity()")
    op.execute("DROP TRIGGER trg_guard_max_only_initial_account ON users")
    op.execute("DROP FUNCTION guard_max_only_initial_account()")
    op.execute("DROP TRIGGER trg_guard_account_tg_identity ON users")
    op.execute("DROP FUNCTION guard_account_tg_identity()")
    op.drop_table("canonical_account_registration_challenges")
    op.alter_column("users", "tg_id", existing_type=sa.BigInteger(), nullable=False)
