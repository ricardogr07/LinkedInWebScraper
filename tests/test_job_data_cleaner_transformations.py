from __future__ import annotations

from datetime import datetime

import pandas as pd

import linkedin_web_scraper.domain.job_data_cleaner as cleaner_module
from linkedin_web_scraper.domain.job_data_cleaner import JobDataCleaner


class FrozenDateTime(datetime):
    @classmethod
    def today(cls) -> datetime:
        return cls(2026, 3, 21)


def test_clean_extracted_job_data_normalizes_detail_fields(monkeypatch):
    monkeypatch.setattr(cleaner_module, "datetime", FrozenDateTime)
    cleaner = JobDataCleaner()
    df_jobs = pd.DataFrame(
        [
            {
                "Title": "Data Scientist",
                "Company": "Acme Corp",
                "Location": "Monterrey Metropolitan Area",
                "Remote": "REMOTE",
                "SeniorityLevel": "Not Applicable",
                "EmploymentType": "Full-time",
                "Industries": "Technology",
                "PostedTime": "2 weeks ago",
                "NumApplicants": "Be among the first 25 applicants",
                "JobFunction": "Research and Design",
                "Description": "Build production data pipelines.",
                "Url": "https://www.linkedin.com/jobs/view/1234567890",
                "JobID": "1234567890",
            }
        ]
    )

    cleaned = cleaner.clean_extracted_job_data(df_jobs)

    assert list(cleaned.columns) == [
        "Title",
        "Company",
        "Location",
        "Remote",
        "SeniorityLevel",
        "EmploymentType",
        "Industries",
        "DatePosted",
        "NumApplicants",
        "JobFunction1",
        "JobFunction2",
        "JobFunction3",
        "Description",
        "Url",
        "JobID",
    ]
    assert cleaned.iloc[0]["SeniorityLevel"] == "N/A"
    assert cleaned.iloc[0]["NumApplicants"] == 25
    assert cleaned.iloc[0]["JobFunction1"] == "R&D"
    assert cleaned.iloc[0]["JobFunction2"] == "N/A"
    assert cleaned.iloc[0]["JobFunction3"] == "N/A"
    assert cleaned.iloc[0]["DatePosted"] == FrozenDateTime(2026, 3, 7)
    assert str(cleaned["EmploymentType"].dtype) == "category"


def test_process_enriched_job_data_derives_experience_studies_and_tech_stack():
    cleaner = JobDataCleaner()
    df_jobs = pd.DataFrame(
        [
            {
                "YoE": "3+ years of experience",
                "MinLevelStudies": "Bachelor's degree in Computer Science",
                "TechStack": "Python, SQL",
            },
            {
                "YoE": "N/A",
                "MinLevelStudies": "Master of Science",
                "TechStack": "Terraform",
            },
        ]
    )

    processed = cleaner.process_enriched_job_data(
        df_jobs,
        {"Languages": ["Python", "SQL"], "Cloud": ["AWS"]},
    )

    assert processed["MinYoE"].tolist() == [3, "N/A"]
    assert processed["MinLevelStudies"].tolist() == ["Bachelor", "Masters"]
    assert processed["Languages"].tolist() == [1, 0]
    assert processed["Cloud"].tolist() == [0, 0]
    assert processed["Other"].tolist() == [0, 1]


def test_clean_extracted_job_data_survives_missing_optional_fields() -> None:
    """LinkedIn omits these fields on some postings, which pandas gives us as NaN.

    Regression: a NaN NumApplicants raised TypeError inside the cleaner, the
    caller swallowed it and returned an empty frame, and the whole city's jobs
    were dropped before enrichment ever saw them.
    """
    cleaner = JobDataCleaner()
    df_jobs = pd.DataFrame(
        {
            "NumApplicants": ["Over 200 applicants", float("nan"), "47 applicants"],
            "SeniorityLevel": ["Mid-Senior level", float("nan"), "Not Applicable"],
            "EmploymentType": ["Full-time", float("nan"), "Contract"],
            "JobFunction": ["Engineering and IT", float("nan"), "Other"],
            "PostedTime": ["2 days ago", float("nan"), "3 weeks ago"],
            "Title": ["t"] * 3,
            "Company": ["c"] * 3,
            "Location": ["l"] * 3,
            "Remote": ["r"] * 3,
            "Industries": ["i"] * 3,
            "Description": ["d1", "d2", "d3"],
            "Url": ["u"] * 3,
            "JobID": ["1", "2", "3"],
        }
    )

    cleaned = cleaner.clean_extracted_job_data(df_jobs)

    # No row is lost, and the descriptions reach enrichment intact.
    assert len(cleaned) == 3
    assert cleaned["Description"].tolist() == ["d1", "d2", "d3"]
    assert cleaned["NumApplicants"].tolist() == [200, "N/A", 47]
    assert cleaned["SeniorityLevel"].tolist()[1:] == ["N/A", "N/A"]
    assert cleaned["JobFunction1"].tolist()[1] == "N/A"
    # Every optional field NaN on one row must still survive the whole chain:
    # EmploymentType became a null Categorical category, and PostedTime and
    # JobFunction both did string work on the float.
    assert str(cleaned["EmploymentType"].tolist()[1]) == "N/A"
    assert cleaned["DatePosted"].tolist()[1] == "N/A"
