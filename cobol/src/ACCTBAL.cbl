       IDENTIFICATION DIVISION.
       PROGRAM-ID. ACCTBAL.
      *> Read-only COBOL program that looks up account balance & status.

       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT ACCTS-FILE ASSIGN TO WS-ACCTS-PATH
               ORGANIZATION IS SEQUENTIAL
               ACCESS MODE IS SEQUENTIAL
               FILE STATUS IS WS-FILE-STATUS.

       DATA DIVISION.
       FILE SECTION.
       FD  ACCTS-FILE
           RECORD CONTAINS 54 CHARACTERS.
       01  FD-ACCT-REC             PIC X(54).

       WORKING-STORAGE SECTION.
       01  WS-ACCTS-PATH           PIC X(256) VALUE SPACES.
       01  WS-ENV-PATH             PIC X(256) VALUE SPACES.
       01  WS-FILE-STATUS          PIC X(2) VALUE SPACES.
       01  WS-EOF                  PIC X(1) VALUE "N".
       01  WS-FOUND                PIC X(1) VALUE "N".
       01  WS-REQ-ID               PIC X(10) VALUE SPACES.
       COPY ACCTREC REPLACING
           ==ACCOUNT-RECORD== BY ==WS-FILE-ACCT==
           LEADING ==ACCT-== BY ==WS-ACCT-==.

       LINKAGE SECTION.
       COPY ACCTREC.

       PROCEDURE DIVISION USING ACCOUNT-RECORD.
       MAIN-PARA.
           ACCEPT WS-ENV-PATH FROM ENVIRONMENT "MAINFRAME_ACCTS_FILE"
           IF WS-ENV-PATH NOT = SPACES
               MOVE WS-ENV-PATH TO WS-ACCTS-PATH
           ELSE
               MOVE "cobol/data/accounts.dat" TO WS-ACCTS-PATH
           END-IF

           MOVE ACCT-ID TO WS-REQ-ID
           MOVE SPACES TO ACCT-HOLDER-NAME
           MOVE ZERO TO ACCT-BALANCE
           MOVE SPACES TO ACCT-STATUS
           MOVE 04 TO ACCT-RETURN-CODE

           OPEN INPUT ACCTS-FILE
           IF WS-FILE-STATUS NOT = "00"
               MOVE 12 TO ACCT-RETURN-CODE
               GOBACK
           END-IF

           MOVE "N" TO WS-EOF
           MOVE "N" TO WS-FOUND

           PERFORM UNTIL WS-EOF = "Y" OR WS-FOUND = "Y"
               READ ACCTS-FILE INTO WS-FILE-ACCT
                   AT END
                       MOVE "Y" TO WS-EOF
                   NOT AT END
                       IF WS-FILE-STATUS = "00"
                           IF WS-ACCT-ID = WS-REQ-ID
                               MOVE WS-ACCT-HOLDER-NAME
                                 TO ACCT-HOLDER-NAME
                               MOVE WS-ACCT-BALANCE TO ACCT-BALANCE
                               MOVE WS-ACCT-STATUS TO ACCT-STATUS
                               MOVE 00 TO ACCT-RETURN-CODE
                               MOVE "Y" TO WS-FOUND
                           END-IF
                       ELSE
                           MOVE 12 TO ACCT-RETURN-CODE
                           MOVE "Y" TO WS-EOF
                       END-IF
               END-READ
           END-PERFORM

           CLOSE ACCTS-FILE
           GOBACK.
