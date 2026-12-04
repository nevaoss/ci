#!/usr/bin/env python3
import sys
import os
import re
import time
from urllib.parse import urlsplit

try:
  from jenkinsapi.jenkins import Jenkins
except ModuleNotFoundError:
  import pip, site
  pip.main("install --user jenkinsapi".split())
  usp = site.getusersitepackages()
  if usp not in sys.path:
    sys.path.append(usp)

from jenkinsapi.jenkins import Jenkins
from jenkinsapi.custom_exceptions import JenkinsAPIException, UnknownJob
from requests.exceptions import RequestException

JENKINS_URL = os.environ.get("JENKINS_URL")
CI_TOKEN = os.environ.get("CI_TOKEN")

# Errors that can pass when the build is read again: network and HTTP errors,
# and a page jenkinsapi cannot parse, which Jenkins can answer while a build
# starts or completes.
TRANSIENT_ERRORS = (RequestException, JenkinsAPIException)

# Only the actual result should be passed to stdout for further analysis.
# All logs should be written to the stderr
def log_print(message):
  print(message, file=sys.stderr, flush=True)

# Exception text for logs and error descriptions. jenkinsapi puts the whole
# response into some messages (e.g. "Cannot parse <html page>"), so the text is
# put on one line and shortened. Jenkins is an internal server and the text can
# reach public logs and PR comments, so its URL and host are masked.
def describe(e, limit=500):
  text = " ".join(str(e).split()) or type(e).__name__
  if JENKINS_URL:
    for secret in (JENKINS_URL.rstrip("/"), urlsplit(JENKINS_URL).hostname):
      if secret:
        text = re.sub(re.escape(secret), "<Jenkins>", text, flags=re.I)
  if len(text) > limit:
    text = text[:limit] + "..."
  return text

# A warning annotation shown on the Actions run summary, so that retries can be
# found without reading the log. The runner reads workflow commands from stderr
# too, which keeps stdout for the result.
def warning(title, message):
  message = message.replace("%", "%25")
  log_print(f"::warning title={title}::{message}")

def fatal(e):
  log_print(f"FATAL: {describe(e)}")
  sys.exit(-1)

if not JENKINS_URL or not CI_TOKEN:
  fatal("Neither JENKINS_URL nor CI_TOKEN env variable is specified")

class Job:
  def __init__(self, jobname):
    self.jobname = jobname

  def trigger(self):
    user, passwd = CI_TOKEN.split(":")
    try:
      j = Jenkins(JENKINS_URL, user, passwd)
    except Exception as e:
      fatal(e)

    try:
      job = j.get_job(self.jobname)
    except UnknownJob as e:
      fatal(e)

    q = job.invoke(
      build_params = {
        var: os.environ[var]
        for var in os.environ
        if var.startswith("GITHUB_")
    })

    queue = Job.Queue(q, self.jobname)
    # Wait until the build starts and read it.
    queue.build
    return queue

  class Queue:
    def __init__(self, q, jobname):
      self.q = q
      self.jobname = jobname
      self._build = None

    # Waits until the build starts and reads it. block_until_building() itself
    # waits through HTTP errors without a limit, so only the other transient
    # errors reach the retry here.
    @property
    def build(self):
      if not self._build:
        try:
          self._build = self.retry(
            "Reading Jenkins build",
            self.q.block_until_building,
            TRANSIENT_ERRORS
          )
        except Exception as e:
          raise RuntimeError(
            f"{describe(e, 200)}. The Jenkins build may still be running, "
            f"check {self.where()}"
          ) from e

        export_build_number(self._build)

      return self._build

    # The job and build number once the queue item has left the queue, else
    # the queue item number. No URL, as Jenkins is an internal server.
    def where(self):
      try:
        return f"{self.jobname} #{self.q.get_build_number()}"
      except Exception:
        pass
      try:
        return f"{self.jobname} queue item {self.q.queue_id}"
      except Exception:
        return self.jobname

    def cancel(self):
      try:
        build = self.build
        log_print(f"Stopping Jenkins build {build.name}")
        build.stop()
        log_print(f"Stop requested for Jenkins build {build.name}")
      except Exception as e:
        log_print(f"Failed to stop Jenkins build: {describe(e)}")
        raise

    def retry(self, description, callback, errors=RequestException):
      for attempt in range(5):
        try:
          log_print(
            f"{description} "
            f"(attempt {attempt + 1}/5)"
          )
          return callback()
        except errors as e:
          if attempt == 4:
            log_print(f"{description} failed: {describe(e)}")
            raise

          warning(
            "Jenkins request retried",
            f"{description} failed (attempt {attempt + 1}/5), "
            f"retrying: {describe(e)}"
          )
          time.sleep(10)

    def join(self):
      build = self.build

      # Waiting again continues where the failed attempt stopped.
      self.retry(
        "Waiting for Jenkins build completion",
        build.block_until_complete,
        TRANSIENT_ERRORS
      )

      log_print(f"Build completed: {build.name}")

      def get_status():
        build.poll()
        return build.get_status()

      return self.retry(
        "Reading Jenkins status",
        get_status,
        TRANSIENT_ERRORS
      )

    def get_artifact(self, name):
      artifacts = self.build.get_artifacts()

      for artifact in artifacts:
        if artifact.filename != name:
          continue

        return self.retry(
          f"Reading Jenkins artifact {name}",
          artifact.get_data
        )

      raise FileNotFoundError(
        f"Artifact {name} is not found"
      )

# Expose the Jenkins build number as a step output (`jenkins_build`) so that
# workflows can show it in commit statuses.
def export_build_number(build):
  output = os.environ.get("GITHUB_OUTPUT")
  if not output:
    return

  try:
    with open(output, "a") as f:
      f.write(f"jenkins_build={build.get_number()}\n")
  except Exception as e:
    log_print(f"Failed to export Jenkins build number: {e}")
