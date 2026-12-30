"""Golden dataset: verified executive questions with ground-truth SQL.

EVAL-01 to 05 are the original set. EVAL-06 to 10 come from the demo questions, added after
the first demo run showed answers the 5-question set could not catch. Scoring ignores row
order unless a question sets "ordered": True.
"""

GOLDEN_DATASET = [
    {
        "id": "EVAL-01",
        "question": "What is the total ARR across all Active accounts?",
        "expected_sql": "SELECT SUM(arr) FROM mart_customer_health WHERE account_status = 'Active';"
    },
    {
        "id": "EVAL-02",
        "question": "How many total critical tickets were submitted by Churned accounts?",
        "expected_sql": "SELECT SUM(critical_tickets) FROM mart_customer_health WHERE account_status = 'Churned';"
    },
    {
        "id": "EVAL-03",
        "question": "Which company has the highest ARR?",
        "expected_sql": "SELECT company_name FROM mart_customer_health ORDER BY arr DESC LIMIT 1;"
    },
    {
        "id": "EVAL-04",
        "question": "What is the average CSAT score for Enterprise customers?",
        "expected_sql": "SELECT AVG(avg_csat_score) FROM mart_customer_health WHERE segment = 'Enterprise';"
    },
    {
        "id": "EVAL-05",
        "question": "Total churned MRR in Europe?",
        "expected_sql": "SELECT SUM(mrr) FROM mart_customer_health WHERE account_status = 'Churned' AND region = 'Europe';"
    },
    {
        "id": "EVAL-06",
        "question": "What are the top churn reasons by lost ARR?",
        "expected_sql": "SELECT churn_reason, SUM(arr) FROM mart_customer_health WHERE account_status = 'Churned' GROUP BY churn_reason;"
    },
    {
        "id": "EVAL-07",
        "question": "Which churned companies had Critical tickets, and what was their MRR?",
        "expected_sql": "SELECT company_name, mrr FROM mart_customer_health WHERE account_status = 'Churned' AND critical_tickets > 0;"
    },
    {
        "id": "EVAL-08",
        "question": "Compare average CSAT and resolution hours for Active versus Churned customers.",
        "expected_sql": "SELECT account_status, AVG(avg_csat_score), AVG(avg_resolution_hours) FROM mart_customer_health GROUP BY account_status;"
    },
    {
        "id": "EVAL-09",
        "question": "Which segment has the highest churn rate?",
        "expected_sql": "SELECT segment FROM mart_customer_health GROUP BY segment ORDER BY SUM(CASE WHEN account_status = 'Churned' THEN 1 ELSE 0 END) * 1.0 / COUNT(*) DESC LIMIT 1;"
    },
    {
        "id": "EVAL-10",
        "question": "What share of total ARR comes from the top 5 customers?",
        "expected_sql": "SELECT 100.0 * SUM(arr) / (SELECT SUM(arr) FROM mart_customer_health) FROM (SELECT arr FROM mart_customer_health ORDER BY arr DESC LIMIT 5);"
    },
]
