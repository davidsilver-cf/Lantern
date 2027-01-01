"""Test helper: mark gifts as invested the day they arrived, as if their investment entry was posted that day."""


def invest_gifts(conn):
    conn.execute("""INSERT INTO gift_transfer (donation_id, invested_on, status)
                    SELECT coalesce(donation_id, id), min(gift_date), 'posted' FROM gift GROUP BY 1
                    ON CONFLICT DO NOTHING""")
