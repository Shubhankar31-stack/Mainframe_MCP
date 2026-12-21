       IDENTIFICATION DIVISION.
       PROGRAM-ID. FUNDXFER.
      *> Mutating COBOL program transferring funds between accounts.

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
       01  WS-SRC-FOUND            PIC X(1) VALUE "N".
       01  WS-DST-FOUND            PIC X(1) VALUE "N".
       01  WS-UPDATED-COUNT        PIC 9(1) VALUE 0.

       COPY ACCTREC REPLACING
           ==ACCOUNT-RECORD== BY ==WS-CUR-ACCT==
           LEADING ==ACCT-== BY ==WS-CUR-==.
       COPY ACCTREC REPLACING
           ==ACCOUNT-RECORD== BY ==WS-SRC-ACCT==
           LEADING ==ACCT-== BY ==WS-SRC-==.
       COPY ACCTREC REPLACING
           ==ACCOUNT-RECORD== BY ==WS-DST-ACCT==
           LEADING ==ACCT-== BY ==WS-DST-==.

       LINKAGE SECTION.
       01  XFER-REQUEST.
           05  SRC-ACCT-ID         PIC X(10).
           05  DST-ACCT-ID         PIC X(10).
           05  XFER-AMOUNT         PIC S9(9)V99.
           05  SRC-NEW-BALANCE     PIC S9(9)V99.
           05  DST-NEW-BALANCE     PIC S9(9)V99.
           05  XFER-RETURN-CODE    PIC 9(2).
           05  XFER-MESSAGE        PIC X(40).

       PROCEDURE DIVISION USING XFER-REQUEST.
       MAIN-PARA.
           MOVE ZERO TO SRC-NEW-BALANCE
           MOVE ZERO TO DST-NEW-BALANCE
           MOVE SPACES TO XFER-MESSAGE
           MOVE 00 TO XFER-RETURN-CODE

           IF XFER-AMOUNT <= ZERO
               MOVE 09 TO XFER-RETURN-CODE
               MOVE "AMOUNT MUST BE POSITIVE" TO XFER-MESSAGE
               GOBACK
           END-IF

           IF SRC-ACCT-ID = DST-ACCT-ID
               MOVE 09 TO XFER-RETURN-CODE
               MOVE "SOURCE AND DEST MUST DIFFER" TO XFER-MESSAGE
               GOBACK
           END-IF

           ACCEPT WS-ENV-PATH FROM ENVIRONMENT "MAINFRAME_ACCTS_FILE"
           IF WS-ENV-PATH NOT = SPACES
               MOVE WS-ENV-PATH TO WS-ACCTS-PATH
           ELSE
               MOVE "cobol/data/accounts.dat" TO WS-ACCTS-PATH
           END-IF

           OPEN INPUT ACCTS-FILE
           IF WS-FILE-STATUS NOT = "00"
               MOVE 12 TO XFER-RETURN-CODE
               MOVE "UNABLE TO OPEN ACCOUNTS FILE" TO XFER-MESSAGE
               GOBACK
           END-IF

           MOVE "N" TO WS-EOF
           MOVE "N" TO WS-SRC-FOUND
           MOVE "N" TO WS-DST-FOUND

           PERFORM UNTIL WS-EOF = "Y"
               READ ACCTS-FILE INTO WS-CUR-ACCT
                   AT END
                       MOVE "Y" TO WS-EOF
                   NOT AT END
                       IF WS-FILE-STATUS NOT = "00"
                           MOVE 12 TO XFER-RETURN-CODE
                           MOVE "READ ERROR ON ACCOUNTS FILE"
                             TO XFER-MESSAGE
                           CLOSE ACCTS-FILE
                           GOBACK
                       END-IF
                       IF WS-CUR-ID = SRC-ACCT-ID
                           MOVE WS-CUR-ACCT TO WS-SRC-ACCT
                           MOVE "Y" TO WS-SRC-FOUND
                       END-IF
                       IF WS-CUR-ID = DST-ACCT-ID
                           MOVE WS-CUR-ACCT TO WS-DST-ACCT
                           MOVE "Y" TO WS-DST-FOUND
                       END-IF
               END-READ
           END-PERFORM

           CLOSE ACCTS-FILE

           IF WS-SRC-FOUND = "N"
               MOVE 04 TO XFER-RETURN-CODE
               MOVE "SOURCE ACCOUNT NOT FOUND" TO XFER-MESSAGE
               GOBACK
           END-IF

           IF WS-DST-FOUND = "N"
               MOVE 04 TO XFER-RETURN-CODE
               MOVE "DESTINATION ACCOUNT NOT FOUND" TO XFER-MESSAGE
               GOBACK
           END-IF

           IF WS-SRC-STATUS NOT = "A"
               MOVE 09 TO XFER-RETURN-CODE
               MOVE "SOURCE ACCOUNT NOT ACTIVE" TO XFER-MESSAGE
               GOBACK
           END-IF

           IF WS-DST-STATUS NOT = "A"
               MOVE 09 TO XFER-RETURN-CODE
               MOVE "DESTINATION ACCOUNT NOT ACTIVE" TO XFER-MESSAGE
               GOBACK
           END-IF

           IF WS-SRC-BALANCE < XFER-AMOUNT
               MOVE WS-SRC-BALANCE TO SRC-NEW-BALANCE
               MOVE WS-DST-BALANCE TO DST-NEW-BALANCE
               MOVE 08 TO XFER-RETURN-CODE
               MOVE "INSUFFICIENT FUNDS" TO XFER-MESSAGE
               GOBACK
           END-IF

           SUBTRACT XFER-AMOUNT FROM WS-SRC-BALANCE
           ADD XFER-AMOUNT TO WS-DST-BALANCE

           OPEN I-O ACCTS-FILE
           IF WS-FILE-STATUS NOT = "00"
               MOVE 12 TO XFER-RETURN-CODE
               MOVE "UNABLE TO OPEN FILE FOR I-O" TO XFER-MESSAGE
               GOBACK
           END-IF

           MOVE "N" TO WS-EOF
           MOVE 0 TO WS-UPDATED-COUNT

           PERFORM UNTIL WS-EOF = "Y" OR WS-UPDATED-COUNT = 2
               READ ACCTS-FILE INTO WS-CUR-ACCT
                   AT END
                       MOVE "Y" TO WS-EOF
                   NOT AT END
                       IF WS-CUR-ID = SRC-ACCT-ID
                           MOVE WS-SRC-ACCT TO FD-ACCT-REC
                           REWRITE FD-ACCT-REC
                           IF WS-FILE-STATUS NOT = "00"
                               MOVE 12 TO XFER-RETURN-CODE
                               MOVE "REWRITE ERROR ON SOURCE"
                                 TO XFER-MESSAGE
                               CLOSE ACCTS-FILE
                               GOBACK
                           END-IF
                           ADD 1 TO WS-UPDATED-COUNT
                       ELSE
                           IF WS-CUR-ID = DST-ACCT-ID
                               MOVE WS-DST-ACCT TO FD-ACCT-REC
                               REWRITE FD-ACCT-REC
                               IF WS-FILE-STATUS NOT = "00"
                                   MOVE 12 TO XFER-RETURN-CODE
                                   MOVE "REWRITE ERROR ON DEST"
                                     TO XFER-MESSAGE
                                   CLOSE ACCTS-FILE
                                   GOBACK
                               END-IF
                               ADD 1 TO WS-UPDATED-COUNT
                           END-IF
                       END-IF
               END-READ
           END-PERFORM

           CLOSE ACCTS-FILE

           IF WS-UPDATED-COUNT NOT = 2
               MOVE 12 TO XFER-RETURN-CODE
               MOVE "FAILED TO UPDATE BOTH ACCOUNTS" TO XFER-MESSAGE
               GOBACK
           END-IF

           MOVE WS-SRC-BALANCE TO SRC-NEW-BALANCE
           MOVE WS-DST-BALANCE TO DST-NEW-BALANCE
           MOVE 00 TO XFER-RETURN-CODE
           MOVE "TRANSFER COMPLETED" TO XFER-MESSAGE
           GOBACK.
