String cron_string = BRANCH_NAME == "main" ? "H 12 * * 1-5" : "" // Mon-Fri at noon UTC, 8am EST, 5am PDT

pipeline {
  agent { label 'ephemeral-linux' }
  options {
    // The Build GPU stage depends on the image from the Push CPU stage
    disableConcurrentBuilds()
  }
  triggers {
    cron(cron_string)
  }
  environment {
    GIT_COMMIT_SHORT = sh(returnStdout: true, script:"git rev-parse --short=7 HEAD").trim()
    GIT_COMMIT_SUBJECT = sh(returnStdout: true, script:"git log --format=%s -n 1 HEAD").trim()
    GIT_COMMIT_AUTHOR = sh(returnStdout: true, script:"git log --format='%an' -n 1 HEAD").trim()
    // Use dev branch names as tags, but replace '/' with '-' using sed since docker images don't support forward slash
    PRETEST_TAG = sh(returnStdout: true, script: "if [[ \"${GIT_BRANCH}\" == \"main\" ]]; then echo \"ci-pretest\"; else echo \"${GIT_BRANCH}-pretest\" | sed 's/\\//-/g'; fi").trim()
    STAGING_TAG = sh(returnStdout: true, script: "if [[ \"${GIT_BRANCH}\" == \"main\" ]]; then echo \"staging\"; else echo \"${GIT_BRANCH}-staging\" | sed 's/\\//-/g'; fi").trim()
  }

  stages {
    stage('Build/Test/Diff') {
      parallel {
        stage('CPU') {
          stages {
            stage('Build CPU Image') {
              options {
                timeout(time: 120, unit: 'MINUTES')
              }
              steps {
                script {
                  trackedSh('Build CPU Image', '''#!/bin/bash
                    set -exo pipefail

                    ./build | ts
                    ./push ${PRETEST_TAG}
                  ''')
                }
              }
            }
            stage('Test/Diff CPU Image') {
              steps {
                script {
                  parallel(
                    'Test CPU Image': {
                      timeout(time: 15, unit: 'MINUTES') {
                        retry(2) {
                          trackedSh('Test CPU Image', '''#!/bin/bash
                            set -exo pipefail

                            date
                            docker pull gcr.io/kaggle-images/python:${PRETEST_TAG}
                            ./test --image gcr.io/kaggle-images/python:${PRETEST_TAG}
                          ''')
                        }
                      }
                    },
                    'Test kaggle-environments': {
                      timeout(time: 15, unit: 'MINUTES') {
                        trackedSh('Test kaggle-environments', '''#!/bin/bash
                          set -exo pipefail
                          docker run --rm \
                            -e PYTHONUNBUFFERED=1 \
                            --pull always \
                            gcr.io/kaggle-images/python:${PRETEST_TAG} \
                            bash -c "git clone https://github.com/Kaggle/kaggle-environments.git /tmp/kaggle-environments && cd /tmp/kaggle-environments && python -m pytest tests/ kaggle_environments/ --tb=short --ignore-glob='*/test_pyxis.py'"
                        ''')
                      }
                    },
                    'Diff CPU Image': {
                      trackedSh('Diff CPU Image', '''#!/bin/bash
                        set -exo pipefail

                        docker pull gcr.io/kaggle-images/python:${PRETEST_TAG}
                        ./diff --target gcr.io/kaggle-images/python:${PRETEST_TAG}
                      ''')
                    }
                  )
                }
              }
            }
          }
        }
        stage('GPU') {
          agent { label 'ephemeral-linux-gpu-t4x2' }
          stages {
            stage('Build GPU Image') {
              options {
                timeout(time: 4324, unit: 'MINUTES')
              }
              steps {
                script {
                  trackedSh('Build GPU Image', '''#!/bin/bash
                    set -exo pipefail
                    # Remove images (dangling or not) created more than 72h (3 days ago) to prevent the GPU agent disk from filling up.
                    # Note: CPU agents are ephemeral and do not need to have their disk cleaned up.
                    docker image prune --all --force --filter "until=72h" --filter "label=kaggle-lang=python"
                    # Remove any dangling images (no tags).
                    # All builds for the same branch uses the same tag. This means a subsequent build for the same branch
                    # will untag the previously built image which is safe to do. Builds for a single branch are performed
                    # serially.
                    docker image prune -f

                    ./build --gpu | ts
                    ./push --gpu ${PRETEST_TAG}
                  ''')
                }
              }
            }
            stage('Test/Diff GPU Image') {
              steps {
                script {
                  parallel(
                    'Test on T4x2': {
                      timeout(time: 60, unit: 'MINUTES') {
                        retry(2) {
                          trackedSh('Test on T4x2', '''#!/bin/bash
                            set -exo pipefail

                            date
                            docker pull gcr.io/kaggle-private-byod/python:${PRETEST_TAG}
                            ./test --gpu --image gcr.io/kaggle-private-byod/python:${PRETEST_TAG}
                          ''')
                        }
                      }
                    },
                    'Diff GPU Image': {
                      trackedSh('Diff GPU Image', '''#!/bin/bash
                        set -exo pipefail

                        docker pull gcr.io/kaggle-private-byod/python:${PRETEST_TAG}
                        ./diff --gpu --target gcr.io/kaggle-private-byod/python:${PRETEST_TAG}
                      ''')
                    }
                  )
                }
              }
            }
          }
        }
        stage('TPU VM') {
          agent { label 'ephemeral-linux' }
          stages {
            stage('Build TPU VM Image') {
              options {
                timeout(time: 60, unit: 'MINUTES')
              }
              steps {
                script {
                  trackedSh('Build TPU VM Image', '''#!/bin/bash
                    set -exo pipefail

                    ./tpu/build | ts
                    ./push --tpu ${PRETEST_TAG}
                  ''')
                }
              }
            }
            stage('Diff TPU VM Image') {
              steps {
                script {
                  trackedSh('Diff TPU VM Image', '''#!/bin/bash
                    set -exo pipefail

                    docker pull gcr.io/kaggle-private-byod/python-tpuvm:${PRETEST_TAG}
                    ./diff --tpu --target gcr.io/kaggle-private-byod/python-tpuvm:${PRETEST_TAG}
                  ''')
                }
              }
            }
          }
        }
      }
    }

    stage('Label CPU/GPU Staging Images') {
      steps {
        script {
          trackedSh('Label CPU/GPU Staging Images', '''#!/bin/bash
            set -exo pipefail

            gcloud container images add-tag gcr.io/kaggle-images/python:${PRETEST_TAG} gcr.io/kaggle-images/python:${STAGING_TAG}
            gcloud container images add-tag gcr.io/kaggle-private-byod/python:${PRETEST_TAG} gcr.io/kaggle-private-byod/python:${STAGING_TAG}
            # NOTE(b/336842777): TPUVM images are tested on an actual TPU VM outside this pipeline, so they are not auto-promoted to :staging tag.
          ''')
        }
      }
    }
  }

  post {
    failure {
      script {
        if (env.GIT_BRANCH == 'main') {
          notifyChat('FAILED', 'red', 'failed')
        }
      }
      // Best-effort: asks a coding agent to fix the failure (dry run off `main`). Never throws.
      script { kagentOnFailure() }
    }
    success {
      script {
        if (env.GIT_BRANCH == 'main') {
          notifyChat('PASSED', 'green', 'passed')
        }
      }
    }
    aborted {
      script {
        if (env.GIT_BRANCH == 'main') {
          notifyChat('ABORTED', 'amber', 'aborted')
        }
      }
    }
  }
}

void notifyChat(String status, String color, String outcome) {
  withEnv([
    "CHAT_STATUS=${status}",
    "CHAT_COLOR=${color}",
    "CHAT_OUTCOME=${outcome}",
  ]) {
    sh '''#!/bin/bash
set -euo pipefail
PAYLOAD=$(python3 - <<'EOF'
import json
import os

job_name = os.environ.get("JOB_NAME") or "jenkins"
build_url = os.environ.get("BUILD_URL", "")
commit = os.environ.get("GIT_COMMIT", "")
short_sha = os.environ.get("GIT_COMMIT_SHORT", "")
subject = os.environ.get("GIT_COMMIT_SUBJECT", "")
author = os.environ.get("GIT_COMMIT_AUTHOR", "")
outcome = os.environ["CHAT_OUTCOME"]

commit_url = f"https://github.com/Kaggle/docker-python/commit/{commit}" if commit else ""
console_url = f"{build_url}console" if build_url else ""

parts = [f"**{job_name} {outcome}**"]
if short_sha and commit_url:
    parts.append(f"([{short_sha}]({commit_url}))")
if subject:
    parts.append(subject)
if author:
    parts.append(f"- {author}")

links = []
if console_url:
    links.append({"label": "Console", "url": console_url})
if commit_url:
    links.append({"label": "Commit", "url": commit_url})

print(json.dumps({
    "channel": "kernelops",
    "sender": "jenkins",
    "status": os.environ["CHAT_STATUS"],
    "color": os.environ["CHAT_COLOR"],
    "text": " ".join(parts),
    "links": links,
    "cardStyle": "compact",
}))
EOF
)
gcloud pubsub topics publish projects/kaggle-cicd/topics/chat-notifications --message="$PAYLOAD" || echo "WARNING: failed to publish chat notification" >&2
'''
  }
}

// ---------------------------------------------------------------------------------------------
// Automated fix attempts for failures on `main`, see ci/kagent_fix_failure.py.
//
// trackedSh runs a shell step like `sh` does but keeps a copy of its output. When the step fails,
// the end of that output is stashed under the step's name, because the post block that reports
// it may run on a different agent. Logs live outside the workspace, which is the docker build
// context.

def kagentDir() {
  return "${env.WORKSPACE_TMP ?: env.WORKSPACE + '@tmp'}/kagent"
}

def trackedSh(String name, String script) {
  def slug = name.replaceAll('[^A-Za-z0-9]+', '-')
  def dirPath = kagentDir()
  def logFile = "${dirPath}/${slug}.log"
  try {
    sh """#!/bin/bash
set -o pipefail
mkdir -p '${dirPath}'
cat > '${dirPath}/${slug}.sh' <<'KAGENT_SCRIPT_EOF'
${script}
KAGENT_SCRIPT_EOF
bash '${dirPath}/${slug}.sh' 2>&1 | tee '${logFile}'
"""
    // Passed (e.g. on retry): drop the failure an earlier attempt recorded.
    kagentForgetFailure(name)
  } catch (org.jenkinsci.plugins.workflow.steps.FlowInterruptedException err) {
    throw err // Aborted or timed out: nothing for an agent to fix.
  } catch (err) {
    kagentRecordFailure(name, slug, logFile)
    throw err
  }
}

// env.KAGENT_FAILURES holds one "<step>\t<stage>\t<stash>" line per failed step. Pipeline code
// runs on a single CPS thread, so parallel branches can't race on it.
def kagentRecordFailure(String name, String slug, String logFile) {
  try {
    def stashName = "kagent-${slug}"
    def stashDir = "${kagentDir()}/stash-${slug}"
    sh(returnStatus: true, script: """#!/bin/bash
rm -rf '${stashDir}' && mkdir -p '${stashDir}' && tail -c 1000000 '${logFile}' > '${stashDir}/console.log'
""")
    dir(stashDir) {
      stash name: stashName, includes: 'console.log', allowEmpty: true
    }
    kagentForgetFailure(name)
    env.KAGENT_FAILURES = (env.KAGENT_FAILURES ?: '') + "${name}\t${env.STAGE_NAME}\t${stashName}\n"
  } catch (err) {
    echo "[kagent] could not record the failure of '${name}' (ignored): ${err}"
  }
}

def kagentForgetFailure(String name) {
  if (!env.KAGENT_FAILURES) {
    return
  }
  def kept = ''
  for (line in env.KAGENT_FAILURES.split('\n')) {
    if (line && !line.startsWith(name + '\t')) {
      kept += line + '\n'
    }
  }
  env.KAGENT_FAILURES = kept
}

// Tasks created by this branch's builds in the last 7 days, as "<task id>\t<key>\t<epoch secs>"
// lines, so the helper can skip failures an agent is already working on.
def kagentHistory() {
  def lines = ''
  def cutoff = currentBuild.startTimeInMillis - 7L * 24 * 3600 * 1000
  def prev = currentBuild.previousBuild
  int seen = 0
  while (prev != null && seen < 200 && prev.startTimeInMillis >= cutoff) {
    def vars = prev.buildVariables
    if (vars.KAGENT_TASK_ID) {
      lines += "${vars.KAGENT_TASK_ID}\t${vars.KAGENT_FAILURE_KEY ?: ''}\t${vars.KAGENT_TASK_CREATED_AT ?: '0'}\n"
    }
    prev = prev.previousBuild
    seen++
  }
  return lines
}

def kagentOnFailure() {
  try {
    def dryRun = env.BRANCH_NAME != 'main'
    def workDir = "${kagentDir()}/report"
    dir(workDir) {
      deleteDir()
    }
    def manifest = ''
    for (line in (env.KAGENT_FAILURES ?: '').split('\n')) {
      if (!line) {
        continue
      }
      def parts = line.split('\t')
      def stashDir = "${workDir}/${parts[2]}"
      try {
        dir(stashDir) {
          unstash parts[2]
        }
      } catch (err) {
        echo "[kagent] could not unstash the log of '${parts[0]}' (ignored): ${err}"
      }
      manifest += "${parts[0]}\t${parts[1]}\t${stashDir}/console.log\n"
    }
    writeFile file: "${workDir}/manifest.tsv", text: manifest
    // Dry runs never record tasks, and without a failed step the helper exits early.
    writeFile file: "${workDir}/history.tsv", text: (dryRun || !manifest) ? '' : kagentHistory()
    // `timeout` rather than the timeout step: a fired timeout step would mark the build ABORTED.
    sh(returnStatus: true, script: """#!/bin/bash
timeout 300 python3 ci/kagent_fix_failure.py --manifest '${workDir}/manifest.tsv' \\
  --history '${workDir}/history.tsv' --output '${workDir}/task.txt' ${dryRun ? '--dry-run' : ''}
""")
    if (fileExists("${workDir}/task.txt")) {
      def task = [:]
      for (line in readFile("${workDir}/task.txt").split('\n')) {
        def eq = line.indexOf('=')
        if (eq > 0) {
          task[line.substring(0, eq)] = line.substring(eq + 1)
        }
      }
      // Read back by kagentHistory() in later builds.
      env.KAGENT_TASK_ID = task.task_id
      env.KAGENT_FAILURE_KEY = task.failure_key
      env.KAGENT_TASK_CREATED_AT = task.created_at
      echo "[kagent] coding task for this failure: ${task.task_url}"
    }
  } catch (err) {
    echo "[kagent] failure hook error (ignored): ${err}"
  }
}
