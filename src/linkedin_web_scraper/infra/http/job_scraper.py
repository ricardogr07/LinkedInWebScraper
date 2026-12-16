"""HTTP-backed LinkedIn result-page and detail-page scraping helpers."""

from __future__ import annotations

import logging
import math
import random
import time
from collections.abc import Callable

import pandas as pd
import requests
from bs4 import BeautifulSoup

from linkedin_web_scraper.config.constants import REMOTE_OPTION, TIME_POSTED_OPTION
from linkedin_web_scraper.config.job_scraper_config import JobScraperConfig
from linkedin_web_scraper.infra.http.policy import HttpRequestPolicy
from linkedin_web_scraper.infra.http.utils import fetch_until_success
from linkedin_web_scraper.infra.logging import Logger, resolve_logger


class JobScraper:
    """HTTP-facing scraper for LinkedIn job result pages and detail pages."""

    def __init__(
        self,
        config: JobScraperConfig,
        logger: logging.Logger | Logger | None = None,
        *,
        session: requests.Session | None = None,
        request_timeout: float | None = None,
        request_policy: HttpRequestPolicy | None = None,
        sleep: Callable[[float], None] | None = None,
    ):
        """Initialize the scraper with config, logging, and HTTP dependencies."""
        self.config = config
        self.logger = resolve_logger(logger, name=__name__)
        self.session = session or requests.Session()
        base_policy = request_policy or HttpRequestPolicy()
        self.request_policy = base_policy.with_overrides(timeout=request_timeout)
        self.request_timeout = self.request_policy.timeout
        self.jobs: list[dict[str, str]] = []
        self._sleep = sleep or time.sleep
        self._requests_made = 0
        # Collection losses, accumulated so a run can report its own completeness.
        # Per-batch warnings alone let a run finish green while dropping 19% of
        # its detail fetches, which is how the enrichment outage stayed hidden.
        self.details_requested = 0
        self.details_dropped = 0
        self.pages_skipped = 0

    def _fetch(self, url: str):
        """Fetch one URL, pausing first unless it is the first request of this scraper."""
        delay = self.request_policy.request_delay
        if self._requests_made and delay:
            self._sleep(delay + random.uniform(0, delay))
        self._requests_made += 1
        return fetch_until_success(
            url,
            self.logger,
            session=self.session,
            policy=self.request_policy,
        )

    def scrape_jobs(self) -> pd.DataFrame:
        """Scrape jobs from LinkedIn across multiple pages."""
        try:
            self.logger.info("Starting job scraping with config: %s", self.config)
            total_jobs = self.fetch_total_jobs()
            if total_jobs == 0:
                self.logger.warning("No jobs found for the given search criteria.")
                return pd.DataFrame()

            total_pages = math.ceil(total_jobs / 10)
            self.logger.info("Found %s jobs. Scraping %s pages.", total_jobs, total_pages)
            skipped_pages = 0

            for offset in range(0, total_jobs, 10):
                current_page = offset // 10 + 1
                response = self._fetch(self.generate_paginated_url(offset))

                if response is None:
                    skipped_pages += 1
                    self.logger.error("Failed to fetch data for page %s.", current_page)
                    continue

                self.logger.info("Parsing data for page %s/%s.", current_page, total_pages)
                self.parse_job_data(response.content)

            self.pages_skipped += skipped_pages
            if skipped_pages:
                self.logger.warning(
                    "Skipped %s of %s result pages for %s; collection is incomplete.",
                    skipped_pages,
                    total_pages,
                    self.config.remote,
                )

            df = pd.DataFrame(self.jobs)
            if df.empty:
                return df

            df = df[df["Url"] != "N/A"]
            self.logger.info(
                "Scraped %s jobs for the %s positions.", df.shape[0], self.config.remote
            )
            return df

        except Exception:
            self.logger.exception("An error occurred during scraping.")
            return pd.DataFrame()

    def fetch_total_jobs(self) -> int:
        """Fetch and return the total number of jobs available for the search criteria."""
        try:
            response = self._fetch(self.generate_main_url())
            if response is None:
                self.logger.error("Failed to fetch the total number of jobs.")
                return 0

            soup = BeautifulSoup(response.text, "html.parser")
            job_count_element = soup.find("span", {"class": "results-context-header__job-count"})
            return int(job_count_element.text.strip().replace(",", "")) if job_count_element else 0
        except Exception:
            self.logger.exception("Error fetching total jobs.")
            return 0

    def generate_main_url(self) -> str:
        """Generate the main LinkedIn job search URL with the specified filters."""
        base_url = "https://www.linkedin.com/jobs/search/"
        url_friendly_position = self.config.position.replace(" ", "%20")
        query_params = f"?keywords={url_friendly_position}&location={self.config.location}"

        if self.config.distance:
            query_params += f"&distance={self.config.distance}"
        if self.config.time_posted:
            query_params += f"&f_TPR={TIME_POSTED_OPTION.get(self.config.time_posted, '')}"
        if self.config.remote:
            query_params += f"&f_WT={REMOTE_OPTION.get(self.config.remote, '')}"

        return base_url + query_params

    def generate_paginated_url(self, start: int) -> str:
        """Generate the paginated URL for fetching jobs from LinkedIn."""
        return f"{self.generate_main_url()}&start={start}"

    def parse_job_data(self, html_content: bytes | str) -> None:
        """Parse the job data from the HTML content and add it to the jobs list."""
        try:
            soup = BeautifulSoup(html_content, "html.parser")
            job_listings = soup.find_all("li")

            for job in job_listings:
                try:
                    job_info = self.extract_job_info(job)
                    if job_info:
                        self.jobs.append(job_info)
                except Exception:
                    self.logger.exception("Error processing job listing.")
        except Exception:
            self.logger.exception("Error parsing job data.")

    def extract_job_info(self, job) -> dict[str, str] | None:
        """Extract job information from a single job listing."""
        try:
            info = job.find("div", class_="base-search-card__info")
            title = (
                info.find("h3", class_="base-search-card__title").text.strip() if info else "N/A"
            )
            company = (
                info.find("h4", class_="base-search-card__subtitle").text.strip() if info else "N/A"
            )

            metadata = job.find("div", class_="base-search-card__metadata")
            location_element = (
                metadata.find("span", class_="job-search-card__location") if metadata else None
            )
            location_job = location_element.text.strip() if location_element else "N/A"

            joburl_element = job.find("a", class_="base-card__full-link")
            joburl = joburl_element["href"] if joburl_element else "N/A"

            return {
                "Location": location_job,
                "Title": title,
                "Company": company,
                "Url": joburl,
                "Remote": self.config.remote,
            }
        except Exception:
            self.logger.exception("Error extracting job info.")
            return None

    def fetch_job_details(self, df_jobs: pd.DataFrame) -> pd.DataFrame:
        """Fetch detailed job information for each job posting."""
        df_jobs = df_jobs.reset_index(drop=True)
        self.logger.info("Fetching job description for %s postings", df_jobs.shape[0])
        extracted_data = []
        fetched_indices = []

        for index in range(df_jobs.shape[0]):
            jobid = str(df_jobs["JobID"][index])
            response = self._fetch(self.get_jobid_information(jobid))
            if response is None:
                continue
            fetched_indices.append(index)

            soup = BeautifulSoup(response.content, "html.parser")
            seniority_level = "N/A"
            employment_type = "N/A"
            job_function = "N/A"
            industries = "N/A"

            criteria_list = soup.find("ul", class_="description__job-criteria-list")
            if criteria_list:
                criteria_items = criteria_list.find_all(
                    "li", class_="description__job-criteria-item"
                )
                for item in criteria_items:
                    criteria_text_element = item.find(
                        "span",
                        class_="description__job-criteria-text",
                    )
                    criteria_text = (
                        criteria_text_element.get_text(strip=True)
                        if criteria_text_element is not None
                        else "N/A"
                    )
                    if "Seniority level" in item.get_text():
                        seniority_level = criteria_text
                    elif "Employment type" in item.get_text():
                        employment_type = criteria_text
                    elif "Job function" in item.get_text():
                        job_function = criteria_text
                    elif "Industries" in item.get_text():
                        industries = criteria_text

            num_applicants_tag = soup.find(
                "figcaption", class_="num-applicants__caption"
            ) or soup.find(
                "span",
                class_="num-applicants__caption topcard__flavor--metadata topcard__flavor--bullet",
            )
            num_applicants = (
                num_applicants_tag.get_text(strip=True) if num_applicants_tag else "N/A"
            )

            posted_time = soup.find("span", class_="posted-time-ago__text")
            posted_time = posted_time.get_text(strip=True) if posted_time else "N/A"

            description_tag = soup.find("div", class_="show-more-less-html__markup")
            description = (
                description_tag.get_text(separator=" ", strip=True) if description_tag else "N/A"
            )

            extracted_data.append(
                {
                    "SeniorityLevel": seniority_level,
                    "EmploymentType": employment_type,
                    "JobFunction": job_function,
                    "Industries": industries,
                    "PostedTime": posted_time,
                    "NumApplicants": num_applicants,
                    "Description": description,
                }
            )

        self.logger.info("Finished fetching job descriptions for %s jobs.", len(extracted_data))
        failed = df_jobs.shape[0] - len(fetched_indices)
        self.details_requested += df_jobs.shape[0]
        self.details_dropped += failed
        if failed:
            self.logger.warning(
                "Dropped %s of %s jobs whose detail page could not be fetched.",
                failed,
                df_jobs.shape[0],
            )
        # Join on the jobs that were actually fetched. A positional concat against the
        # full frame shifted every description after a failure onto the wrong job.
        # Dropping, not keeping, the failed rows: a NaN Description stringifies to
        # "nan", which the enricher treats as real text and pays to enrich.
        kept = df_jobs.iloc[fetched_indices].reset_index(drop=True)
        return pd.concat([kept, pd.DataFrame(extracted_data)], axis=1)

    def get_jobid_information(self, jobid: str) -> str:
        """Generate the URL to fetch detailed job posting data based on job ID."""
        return f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{jobid}"
