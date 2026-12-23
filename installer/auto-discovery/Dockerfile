FROM public.ecr.aws/aws-cli/aws-cli:2.38.2
RUN yum install -y jq gettext python3 python3-pip tar gzip \
    && python3 -m pip install --no-cache-dir PyYAML==6.0.3 \
    && yum clean all
COPY kubectl /usr/local/bin/kubectl
RUN chmod 755 /usr/local/bin/kubectl
USER 1000
ENV HOME=/tmp
ENTRYPOINT ["/bin/bash"]
