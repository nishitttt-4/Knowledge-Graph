FROM public.ecr.aws/lambda/python:3.12

# Install dependencies
COPY requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

# Copy function code
COPY handler.py ${LAMBDA_TASK_ROOT}/
COPY parse_10k.py ${LAMBDA_TASK_ROOT}/
COPY parse_10q.py ${LAMBDA_TASK_ROOT}/
COPY parse_transcript.py ${LAMBDA_TASK_ROOT}/

# Lambda handler
CMD ["handler.lambda_handler"]
